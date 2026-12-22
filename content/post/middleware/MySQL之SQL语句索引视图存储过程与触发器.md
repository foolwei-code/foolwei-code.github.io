+++
date = '2026-12-22T21:58:00+08:00'
draft = false
title = 'MySQL 的 SQL 语句、索引、视图、存储过程与触发器：在 8.0.46 上把每条结论跑一遍'
summary = '把课程笔记里的 SQL、约束、三范式、视图、存储过程、触发器和两阶段提交，拆成 10 个脚本在 MySQL 8.0.46 容器里逐个验证：16 名学生 / 52 条成绩 / 1 万行 t_user，实测 key_len 82→83、Using index、1393/1395/1369、1644、1442、3819，顺手纠正笔记里 13 处说法'
weight = 3
+++

## 引子：笔记里三句话，跑一遍就站不住

课程笔记（《4.2.1 SQL 语句，索引，视图，存储过程，触发器》）里有三句很顺口的话：

- "外键约束：删除父表数据时会联动删除子表关联数据"；
- "每个 SQL 语句在 MySQL 内部被视为一个独立事务，具有原子性"；
- "CREATE DATABASE ... DEFAULT CHARACTER SET utf8，建议显式指定 utf8"。

在服务器上拿 MySQL 8.0.46（Docker 容器 `mysql8`）逐条试：

```text
mysql> DELETE FROM class WHERE cid = 1;
ERROR 1451 (23000): Cannot delete or update a parent row: a foreign key constraint fails
(`sql_blog`.`student`, CONSTRAINT `fk_student_class` FOREIGN KEY (`class_id`) REFERENCES `class` (`cid`))

mysql> START TRANSACTION; INSERT INTO t_ops(name) VALUES ('before_ddl');
mysql> CREATE TABLE t_ddl (id INT PRIMARY KEY);   -- DDL 触发隐式提交
mysql> ROLLBACK;
mysql> SELECT * FROM t_ops WHERE name = 'before_ddl';
+----+------------+
| id | name       |
+----+------------+
|  2 | before_ddl |      -- 回滚不掉

mysql> CREATE DATABASE t_utf8 DEFAULT CHARACTER SET utf8;
mysql> SHOW CREATE DATABASE t_utf8;
CREATE DATABASE `t_utf8` /*!40100 DEFAULT CHARACTER SET utf8mb3 */ ...
mysql> INSERT INTO t_msg(body) VALUES ('hello 😀');
ERROR 1366 (HY000): Incorrect string value: '\xF0\x9F\x98\x80' for column 'body' at row 1
```

三句话都不对，或者说得太满。这就是这篇文章的起点：**把笔记里的每个结论放到真实实例上跑一遍，跑得通的给数字，跑不通的纠正，笔记没展开的（索引、存储过程、触发器、预处理）补成可复现的实验**。

环境与数据：

| 项 | 值 |
|---|---|
| 实例 | MySQL 8.0.46，Docker 容器 `mysql8`，映射 3306 |
| 库 / 表 | `sql_blog`：class / teacher / student / course / score |
| 样例数据 | 3 个班、4 位老师、5 门课、16 名学生、52 条成绩 |
| 压测表 | `t_user`：1 万行，5 个城市各 2000 行，age 18–57，手机号唯一 |
| 关键参数 | sql_mode 含 `STRICT_TRANS_TABLES`、`ONLY_FULL_GROUP_BY`；默认 `REPEATABLE-READ`；`autocommit=1`；`log_bin=ON`、`binlog_format=ROW`、`innodb_flush_log_at_trx_commit=1`、`sync_binlog=1` |
| 代码位置 | 服务器 `/root/study/middleware/mysql`（本机副本 `mysql-note/code`），10 个 SQL 脚本 + README |

![MySQL 的 SQL、索引、视图、存储过程与触发器总览](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222215742941.png)

整篇文章沿着一条线走：一条 SQL 从连接进来怎么被处理（体系结构与事务边界）→ 怎么写、有哪些约束（SQL 分类、CRUD、三范式）→ 怎么写得更准（查询、NULL、三例题）→ 怎么跑得快（索引与 EXPLAIN）→ 怎么封装（视图、存储过程、触发器）→ 怎么落盘不丢（redo / binlog / 两阶段提交）。

## 一、体系结构：连接池、线程模型与 SQL 的原子性

### 1.1 三层与一条 SQL 的旅程

笔记里的分层是对的，只是"连接池"这个词容易和业务侧的连接池混掉——MySQL 内部那部分更准确叫**连接管理组件**：管 fd、管认证、管线程，不做连接复用。三层职责：

| 层 | 组件 | 干什么 | 实测/依据 |
|---|---|---|---|
| 连接层 | Connectors、主线程、每连接线程 | TCP 握手、认证、权限、线程与会话状态 | `SHOW PROCESSLIST` 每个连接一行，`Threads_created=16` |
| Server 层 | Parser、Optimizer、Executor | 词法语法 → AST、成本模型选计划、逐行调引擎 | `EXPLAIN` 的 type / key / rows 都出自优化器 |
| 引擎层 | InnoDB / MyISAM / Memory（可插拔） | 存取、事务、锁、外键、缓冲 | InnoDB 支持事务与行锁，MyISAM 不支持 |

物理文件层面：数据文件 `.ibd`、redo log、undo log、binlog，以及 error log / slow query log。注意 **binlog 是 Server 层写的，redo/undo 是 InnoDB 层写的**，这是后面两阶段提交的由来。

![MySQL 8.0 体系结构：连接层 → Server 层 → 存储引擎层](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222215730736.png)

### 1.2 连接处理：一个连接一个线程

笔记写的是"主线程 `select(listenfd+1, ...)` 监听，`accept` 后 `mysql_thread_create` 起线程，连接线程里 `while(1) do_command()`"。**线程模型是对的，"select + 阻塞 IO"是教学简化**：

- 8.0 在 Linux 上默认用 `poll()` 做连接事件的多路复用（`select` 只是可移植备选，`epoll` 在官方 MySQL 里并不是连接监听默认实现）；
- 连接线程的网络读写仍然是同步完成（一个线程同一时刻只处理一条 SQL），所以"同一连接内 SQL 串行、不同连接之间并行"这个结论成立；
- 想换模型可以配 `thread_handling=pool-of-threads`（线程池），但默认仍是 `one-thread-per-connection`。

实测佐证：

```text
Threads_connected = 1     Threads_created = 16     performance_schema.threads = 38（含后台线程）
SHOW PROCESSLIST:  id=5 event_scheduler Daemon / id=5161 root Query SHOW PROCESSLIST
```

`id` 就是连接线程的 id。38 个线程里大部分是后台线程（IO 线程、purge、page cleaner、event_scheduler 等），不是"连接池里预建的空闲连接"。

### 1.3 一条 SELECT 的旅程

![一条 SELECT 在 8.0 里经过哪几步](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222215746576.png)

流程本身不复杂：连接器验账号与权限 → 分析器做词法/语法分析生成 AST → 优化器枚举计划、按成本选索引和 JOIN 顺序 → 执行器逐行调用引擎的 `read` 接口 → 引擎从 Buffer Pool 或 `.ibd` 取页。

两处需要更新：

1. **查询缓存在 8.0 已整体移除**。笔记在"组件构成"里还写着"Caches 缓存"、"查询缓存（MySQL 5.7 特性）"，实测 8.0.46 里 `SHOW VARIABLES LIKE 'query_cache%'` 没有任何变量；原因是命中率低、失效维护代价大。现在说"缓存"只剩 Buffer Pool、以及应用层的 Redis。
2. **优化器是成本模型，不是规则表**。后面索引章节里会看到一个反直觉的现象：`city='北京' AND age=28` 明明有联合索引 `(city, age)`，优化器却选了单列 `idx_age`——因为两个计划估算行数接近（250 vs 246），而单列索引更小、代价更低（cost 67.5 vs 86.1）。

### 1.4 SQL 的原子性：autocommit 与显式事务

笔记说"每个 SQL 语句在 MySQL 内部被视为一个独立事务，具有原子性"，方向对，但少了一半：

- `autocommit=1`（默认）时，**每条语句**自动包成一个事务，成功即提交，失败即回滚；
- 但**多条语句的原子性必须显式 `START TRANSACTION` / `COMMIT`**，否则第一条提交了、第二条失败，前面的不会回滚；
- 更隐蔽的是 **DDL 会隐式提交当前事务**：实测在事务里 `INSERT` 之后执行 `CREATE TABLE`，再 `ROLLBACK`，那条 `INSERT` 依然在（`before_ddl` 还在表里）。同理 `TRUNCATE`、`DROP` 也会隐式提交。

所以"原子性"要分三层说：单条 DML 的原子性由 autocommit 保证；多条 DML 的原子性由显式事务 + undo 保证；DDL 不参与事务，执行前后都会隐式提交。

## 二、SQL 分类、建表与约束

### 2.1 五类语句：别把 TRUNCATE 当 DML

| 分类 | 语句 | 关键点 |
|---|---|---|
| DQL | `SELECT` | 不改变数据 |
| DML | `INSERT`、`UPDATE`、`DELETE` | 可回滚（在事务里），会写 undo 与 binlog |
| DDL | `CREATE`、`ALTER`、`DROP`、`TRUNCATE` | 隐式提交，不能回滚 |
| DCL | `GRANT`、`REVOKE` | 权限，见 5.4 节 |
| TCL | `COMMIT`、`ROLLBACK`、`SAVEPOINT` | 事务控制 |

最容易混的是 `TRUNCATE`：它删数据，但归类是 DDL（重建表空间），所以**不能回滚、会隐式提交、重置自增**。笔记里"DDL 不可回滚 vs DML 可回滚"这句是对的，只是没点明 TRUNCATE 属于 DDL。

### 2.2 建库建表：utf8 就是 utf8mb3

笔记给的建库模板是 `DEFAULT CHARACTER SET utf8`，并建议显式写 utf8。**在 8.0 里不要这么写**：`utf8` 是 `utf8mb3` 的别名，只支持最多 3 字节的字符，存 emoji 直接报 1366（见引子）。统一用 `utf8mb4`，8.0 默认排序规则是 `utf8mb4_0900_ai_ci`。

本次实验的建表语句（`01_schema.sql`）覆盖了所有常见约束：

```sql
CREATE TABLE student (
  sid INT UNSIGNED NOT NULL AUTO_INCREMENT,
  sname VARCHAR(32) NOT NULL,
  gender ENUM('男','女') NOT NULL,
  class_id INT UNSIGNED NOT NULL,
  phone VARCHAR(20) DEFAULT NULL,
  PRIMARY KEY (sid),
  KEY fk_student_class (class_id),
  CONSTRAINT fk_student_class FOREIGN KEY (class_id) REFERENCES class (cid)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='学生表';

CREATE TABLE score (
  sid INT UNSIGNED NOT NULL AUTO_INCREMENT,
  student_id INT UNSIGNED NOT NULL,
  course_id INT UNSIGNED NOT NULL,
  number DECIMAL(5,2) NOT NULL,
  PRIMARY KEY (sid),
  UNIQUE KEY uk_student_course (student_id, course_id),
  CONSTRAINT fk_score_student FOREIGN KEY (student_id) REFERENCES student (sid) ON DELETE CASCADE,
  CONSTRAINT fk_score_course  FOREIGN KEY (course_id)  REFERENCES course (cid),
  CONSTRAINT chk_score_number CHECK (number BETWEEN 0 AND 100)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

几个细节：金额/分数用 `DECIMAL` 不用 `FLOAT`；`ENUM` 在严格模式下写错值会直接报错而不是存空串；外键列要自己建索引（InnoDB 会自动建，但显式写清楚更好维护）。

### 2.3 约束逐个触发：错误码比定义更好记

`03_ddl_dml.sql` 把每种约束都撞了一遍：

| 约束 | 触发语句 | 实测报错 |
|---|---|---|
| NOT NULL | 省略 `sname` 插入 | `1364: Field 'sname' doesn't have a default value` |
| 主键唯一 | 插入已存在的 `sid=1` | `1062: Duplicate entry '1' for key 'score.PRIMARY'` |
| UNIQUE | 同一学生同一课程再插一条 | `1062: Duplicate entry '16-1' for key 'score.uk_student_course'` |
| CHECK（8.0.16 起真正生效） | `number = 120` | `3819: Check constraint 'chk_score_number' is violated.` |
| ENUM | `gender = '未知'` | `1265: Data truncated for column 'gender' at row 1` |
| 外键默认 RESTRICT | `DELETE FROM class WHERE cid = 1` | `1451: Cannot delete or update a parent row: a foreign key constraint fails` |
| 外键 CASCADE | `DELETE FROM student WHERE sid = 99` | 成功，其成绩行 `1 → 0` 被级联删除 |

**纠错一：外键删除默认不级联**。笔记写"删除父表数据时会联动删除子表关联数据"，那是显式写了 `ON DELETE CASCADE` 的效果；不写时默认是 `RESTRICT`（有子记录就拒绝删除）。父表更新同理，默认 `ON UPDATE RESTRICT`。

**纠错二：MyISAM 的外键"仅注释"** 说法基本准确——MyISAM 会解析外键语法但不做任何约束检查，建表不报错、删父行不报错也不级联。

### 2.4 DROP / TRUNCATE / DELETE：三个动作，三种语义

笔记的对比表方向正确，实测逐条核对后修正两处：

| 维度 | DROP TABLE | TRUNCATE TABLE | DELETE FROM |
|---|---|---|---|
| 类型 | DDL | DDL | DML |
| 删什么 | 表结构 + 数据 + 索引 + 触发器 | 所有数据，保留表结构 | 满足 WHERE 的行 |
| 能否回滚 | 否（隐式提交） | 否（隐式提交） | 能（undo） |
| 自增计数器 | 重置 | 重置（实测插回 id=1） | 不重置（实测剩 4,5,6，下一个 id=7，`Auto_increment=7`） |
| 空间 | 释放 | 释放（重建表空间） | 不立即释放，purge 线程异步回收 |
| binlog | 写（DDL 以语句/Query 事件记录） | 写 | 写（ROW 格式记每行前镜像） |

实测输出：

```text
-- 初始 id 1..5，DELETE id<=3，再插一条
SELECT * FROM t_ops;              -- 4 d / 5 e / 6 f
SHOW TABLE STATUS LIKE 't_ops';   -- Auto_increment = 7

START TRANSACTION; DELETE FROM t_ops WHERE id = 4; SELECT COUNT(*) ...; -- 2
ROLLBACK; SELECT COUNT(*) ...;                                          -- 3

START TRANSACTION; TRUNCATE TABLE t_ops; ROLLBACK;
SELECT COUNT(*) ...;              -- 0，回滚无效
INSERT INTO t_ops(name) VALUES ('x'); SELECT * FROM t_ops;  -- id = 1
```

**纠错三："DELETE 只做标记删除、不立即释放空间"**。InnoDB 的 DELETE 是把记录打上删除标记（delete-mark）并写入 undo，真正的页空间回收由后台 purge 线程做；说"标记删除"不算错，但"不立即释放空间"容易和 MyISAM 的块碎片混为一谈——InnoDB 的空间由 purge 回收并可被新数据复用，`OPTIMIZE TABLE` 才会真正收缩文件。

**纠错四："TRUNCATE 以页为单位删除（InnoDB 页 16KB，至少含 2 行数据）"**。InnoDB 页 16KB 实测没错（`innodb_page_size=16384`），但"至少含 2 行"不成立：行可跨页（溢出页）、大字段更是单独存；TRUNCATE 的机制是丢弃并重建表空间（所以快、不能回滚），不是逐页删。

**纠错五："DROP/TRUNCATE 不记录 binlog 不可回滚"**。不能回滚的原因不是不记 binlog，而是 DDL 隐式提交且没有 undo；语句本身仍会写 binlog。

### 2.5 三范式与反范式

| 范式 | 要求 | 课程里的例子 | 一句话 |
|---|---|---|---|
| 1NF | 每列不可再分 | 地址拆成省/市/详细地址 | 原子性按业务查询需求定，不是越细越好 |
| 2NF | 非主键列完全依赖整个主键 | 订单商品表拆成订单表、商品表、订单商品关联表 | 只针对联合主键，消除部分依赖 |
| 3NF | 非主键列不传递依赖 | 订单表里的客户信息拆到客户表 | 只针对单列主键，消除传递依赖 |

反范式不是"错误设计"，是权衡：冗余字段、汇总表、缓存层换来的是少 JOIN；代价是写放大和一致性维护。本次实验里 `score` 存了 `course_id` 而不是课程名，就是标准 3NF；如果报表查询特别多，可以再加一张按学生汇总的 `student_avg` 汇总表，这就是反范式。

## 三、查询：从 WHERE 到三个例题

### 3.1 基础语法与 NULL 的坑

常规语法不赘述，只记几个实测出来的边界：

```sql
SELECT DISTINCT class_id FROM student;                 -- 去重
SELECT * FROM student WHERE class_id BETWEEN 1 AND 3;  -- 闭区间
SELECT * FROM student WHERE sname LIKE '王%';          -- 王五、王二
SELECT * FROM student WHERE sname LIKE '_二';          -- 王二（_ 恰好一个字符）
SELECT * FROM student ORDER BY sid DESC LIMIT 5;       -- 16,15,14,13,12
SELECT * FROM student ORDER BY sid LIMIT 5, 5;         -- 6..10（offset 从 0 起）
```

NULL 才是真正的坑，`02_queries.sql` 里专门跑了一组：

```text
1 = NULL      -> NULL        1 <> NULL     -> NULL
NULL IS NULL  -> 1           NULL <=> NULL -> 1
1 NOT IN (2, NULL) -> NULL   1 NOT IN (2)  -> 1     1 IN (1, NULL) -> 1

COUNT(*) = 16   COUNT(phone) = 14   COUNT(DISTINCT phone) = 14
WHERE phone <> '13800000001'          -> 13 行（漏掉 phone IS NULL 的 2 行）
WHERE NOT (phone <> '13800000001')    -> 1 行（只命中 sid=1，NULL 行仍不出现）
WHERE phone IS NULL                   -> 2 行（sid=5、15）
```

三条结论：

1. 任何值和 NULL 做 `= / <> / NOT IN` 比较，结果是 `UNKNOWN`（显示为 NULL），在 `WHERE` 里当假处理；判空只能用 `IS NULL` / `IS NOT NULL`，相等比较想"把 NULL 当值"用 `<=>`；
2. `COUNT(*)` 数行，`COUNT(col)` 跳过 NULL；
3. **子查询里 `NOT IN` 遇到 NULL 会让整个结果为空**：

```sql
-- 子查询结果里混进一个 NULL：整体返回 0 行
SELECT COUNT(*) FROM student WHERE sid NOT IN (SELECT 5 UNION ALL SELECT NULL);  -- 0
SELECT COUNT(*) FROM student WHERE sid NOT IN (SELECT 5);                        -- 15
```

所以笔记里"NOT IN 可优化为 LEFT JOIN + IS NULL"要加个前提：**子查询列非空**（或加 `WHERE col IS NOT NULL`），否则语义都不等价，更谈不上优化。

**纠错六："IS NULL 会造成索引失效"**。这句话把两件事混了：`IS NULL` 本身可以走索引（ref/range），本次实测 `WHERE age IS NOT NULL` 走 `ALL`，是因为 age 列几乎全非空、选择率太高，优化器算下来全表扫更便宜。判断标准始终是选择率与成本，不是语法本身。

另外 `GROUP BY` 被笔记描述为"也有去重作用"，更准确的说法是：分组后每组输出一行，看起来像去重；但 8.0 默认开启 `ONLY_FULL_GROUP_BY`，SELECT 列表里只能出现分组列或聚合函数，否则直接报错。

浮点也别踩：

```text
SELECT 0.1 + 0.2 = 0.3;                                  -- 1（字面量是 DECIMAL）
SELECT CAST(0.1 AS DOUBLE) + CAST(0.2 AS DOUBLE) = 0.3;  -- 0
SELECT CAST(0.1 AS DOUBLE) + CAST(0.2 AS DOUBLE);        -- 0.30000000000000004
```

### 3.2 GROUP BY / HAVING：平均分 > 60 的学生

```sql
SELECT student_id, AVG(number) AS avg_score, COUNT(*) AS cnt
FROM score
GROUP BY student_id
HAVING AVG(number) > 60
ORDER BY avg_score DESC;
```

实测 16 人里 10 人过线：

| student_id | avg_score | 科目数 |
|---|---|---|
| 10 | 91.25 | 4 |
| 15 | 87.50 | 2 |
| 5 | 86.50 | 4 |
| 1 | 85.00 | 3 |
| 8 | 83.25 | 4 |
| 13 | 80.00 | 3 |
| 7 | 71.25 | 4 |
| 12 | 70.00 | 3 |
| 3 | 65.00 | 3 |
| 9 | 62.00 | 4 |

没过的 6 人里有两个边界：sid=4 三门平均正好 60.00（`> 60` 不算）、sid=16 两门平均 60.00；sid=2 三门 55/50/45 平均 50.00。

记住执行顺序：`FROM → WHERE → GROUP BY → HAVING → SELECT → ORDER BY → LIMIT`。所以聚合条件必须放 `HAVING`，`WHERE AVG(number) > 60` 会直接报 1111。分组拼接用 `GROUP_CONCAT`：

```sql
SELECT gender, COUNT(*) AS cnt, GROUP_CONCAT(sname ORDER BY sid SEPARATOR ',') AS names
FROM student GROUP BY gender;
-- 男 10：周九,吴十,郑一,王二,冯三,陈四,褚五,卫六,蒋七,沈八
-- 女  6：谢小二,李四,王五,赵六,钱七,孙八
```

### 3.3 例题二：C++高级 与 音视频 两门课的成绩对比

笔记的做法是先把两门课各自查成派生表 `a`、`b`，再连接比较。实测两门课平均分：

```text
C++高级 72.30   音视频 71.40   差值 -0.90
```

写法上有个坑：如果只是"两门课平均分放一行对比"，两个派生表之间没有关联键，`ON a.student_id = b.student_id` 会把"同一学生两门课"的行配对，得到的是学生级别的对比而不是课程级别。要课程级别对比，要么各自聚合成一行再 `CROSS JOIN`（或 `ON 1=1`），要么用标量子查询：

```sql
-- 每个学生的两门课成绩差（INNER JOIN：只比同时报了两门的学生）
SELECT a.student_id, a.number AS cpp, b.number AS av
FROM (SELECT student_id, number FROM score WHERE course_id = 1) AS a
INNER JOIN (SELECT student_id, number FROM score WHERE course_id = 2) AS b
  ON a.student_id = b.student_id
WHERE a.number > b.number;

-- LEFT JOIN 版：只报了 C++ 的学生也算进来（音视频按 0 分），必须用 IFNULL 兜住 NULL
SELECT a.student_id, a.number AS cpp, IFNULL(b.number, 0) AS av
FROM (SELECT student_id, number FROM score WHERE course_id = 1) AS a
LEFT JOIN (SELECT student_id, number FROM score WHERE course_id = 2) AS b
  ON a.student_id = b.student_id
WHERE a.number > IFNULL(b.number, 0);
```

`IFNULL(b.number, 0)` 不是可选项：`NULL > 0` 结果是 NULL，`WHERE` 里当假，只报 C++ 的学生会被静默过滤掉——LEFT JOIN 白写了。

### 3.4 例题三：同时选修课程 1 和 2 的学生

笔记给了两种写法（分组法、联合查询法），实测再加两种更现代的：

```sql
-- ① 分组 + HAVING COUNT = 2（最简洁）
SELECT st.sid, st.sname, GROUP_CONCAT(sc.course_id ORDER BY sc.course_id) AS courses
FROM student st JOIN score sc ON sc.student_id = st.sid
WHERE sc.course_id IN (1, 2)
GROUP BY st.sid, st.sname
HAVING COUNT(DISTINCT sc.course_id) = 2
ORDER BY st.sid;

-- ② 两个 EXISTS（NOT IN 的 NULL 坑免疫）
SELECT sid, sname FROM student st
WHERE EXISTS (SELECT 1 FROM score WHERE student_id = st.sid AND course_id = 1)
  AND EXISTS (SELECT 1 FROM score WHERE student_id = st.sid AND course_id = 2);

-- ③ INTERSECT（8.0.31+ 才支持）
SELECT student_id FROM score WHERE course_id = 1
INTERSECT
SELECT student_id FROM score WHERE course_id = 2;

-- ④ 自连接（笛卡尔积再筛）
SELECT a.student_id FROM score a JOIN score b ON a.student_id = b.student_id
WHERE a.course_id = 1 AND b.course_id = 2;
```

四种写法结果一致：**6 人**（sid 5、6、7、8、9、10），`courses` 都是 `1,2`。效率上 ① 最好：只扫一次 `uk_student_course` 索引的范围（course_id IN (1,2) 覆盖了 10+10 行），分组后过滤；④ 会产生中间结果集再筛，数据量大时最差。笔记说"分组法更优雅、联合查询要建临时表"这个结论对，但原因不是"优雅"，是**扫描次数**。

`HAVING COUNT(DISTINCT sc.course_id) = 2` 里的 `DISTINCT` 不能省：如果某学生同一门课有两条记录（本表有唯一键不会，但没有唯一约束的表会），`COUNT(course_id)` 会数成 2，误判为"选了两门"。

## 四、索引：B+ 树、聚簇索引与 EXPLAIN 实验

笔记的标题里写了"索引"，正文却只有半页概念。这一节用 1 万行的 `t_user` 补全。

```sql
CREATE TABLE t_user (
  id INT UNSIGNED NOT NULL AUTO_INCREMENT,
  name VARCHAR(32) NOT NULL,
  age TINYINT UNSIGNED NOT NULL,
  city VARCHAR(20) NOT NULL,
  phone VARCHAR(20) NOT NULL,
  created DATE NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_phone (phone),
  KEY idx_age (age),
  KEY idx_city_age (city, age),
  KEY idx_created (created)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

`SHOW INDEX FROM t_user` 的基数（Cardinality）：`PRIMARY` 9827、`uk_phone` 9827、`idx_age` 40、`idx_city_age` 的 city 列 5 / age 列 40、`idx_created` 365。基数就是"不同值的个数"，优化器靠它估行数。

### 4.1 聚簇索引与二级索引

![聚簇索引存整行，二级索引存主键：回表与覆盖索引](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222215735365.png)

- **聚簇索引**：InnoDB 的主键就是聚簇索引，叶子节点直接存整行数据，数据页按主键有序。`WHERE id = 100` → `type=const`，`key=PRIMARY`，`key_len=4`，`rows=1`，一次 B+ 树定位。
- **二级索引**：叶子节点只存「索引列 + 主键 id」。`WHERE phone = '13800000100'` → `type=const`，`key=uk_phone`，`key_len=82`，`rows=1`；因为唯一索引等值命中最多一行，优化器直接当常量。
- **回表**：二级索引拿到 id 后再去聚簇索引取整行。`SELECT *` 就要回表；`SELECT phone` 不用，因为 phone 已在索引里。
- **覆盖索引**：查询的列全在索引里，`Extra=Using index`：

```text
EXPLAIN SELECT phone FROM t_user WHERE phone = '13800000100';
-> type=const  key=uk_phone  key_len=82  Extra=Using index

EXPLAIN SELECT city, age FROM t_user WHERE city = '北京' AND age = 25;
-> type=ref  key=idx_city_age  key_len=83  ref=const,const  Extra=Using index
```

`key_len` 能反推用上了联合索引的几列：city 是 `VARCHAR(20)` + utf8mb4 + NOT NULL → 20×4+2 = 82 字节；age 是 `TINYINT UNSIGNED NOT NULL` → 1 字节；两列都用上就是 83。看到 `key_len=82` 就知道只用了 city。

### 4.2 联合索引与最左前缀

![联合索引 (city, age)：最左前缀、key_len 与索引失效](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222215739301.png)

联合索引 `(city, age)` 的排序规则：先按 city 排，city 相同再按 age 排；InnoDB 自动在末尾补主键 id，所以完整键是 `(city, age, id)`。逐条实测：

| 查询 | 计划 | 解读 |
|---|---|---|
| `WHERE city='北京'` | `ref` `idx_city_age` `key_len=82` `rows=2000` | 只用第一列，命中 |
| `WHERE city='北京' AND age=28` | 默认走 `idx_age`（`key_len=1`，`rows=250`，`filtered=20`） | 优化器按成本选了单列索引 |
| 同上 `FORCE INDEX(idx_city_age)` | `ref` `key_len=83` `ref=const,const` `rows=246` | 两列都用上 |
| `WHERE age=28` | `ref` `idx_age` `key_len=1` `rows=250` | 跳过最左列，联合索引用不上 |
| `WHERE age=28 AND city='北京'` | 与上上条完全一致 | WHERE 里的书写顺序不影响 |
| `WHERE city='北京' AND age>30` | `range` `key_len=83` `rows=1250` `Using index condition` | 等值 + 范围，两列都用上 |
| `WHERE city LIKE '北%' AND age>30` | `range` `key_len=83` `rows=2000` `filtered=68.38` `Using index condition` | city 范围 + age 做 ICP |
| `WHERE phone LIKE '138000001%'` | `range` `uk_phone` `key_len=82` `rows=100` `Using index condition` | 非前导模糊可以走范围 |

两个值得展开的点：

**优化器不一定选"看起来最对的"索引**。`city='北京' AND age=28` 明明有联合索引，但 `EXPLAIN ANALYZE` 显示两条路径的真实代价：

```text
-> Filter: (t_user.city = '北京')  (cost=67.5 rows=50) (actual time=0.0726..0.709 rows=250)
   -> Index lookup on t_user using idx_age (age=28)  (cost=67.5 rows=250) (actual time=0.071..0.657 rows=250)
-> Index lookup on t_user using idx_city_age (city='北京', age=28)  (cost=86.1 rows=246) (actual time=0.0828..0.65 rows=250)
```

估算行数几乎一样（250 vs 246），而 `idx_age` 更窄，代价 67.5 低于 86.1，优化器就选了它，city 在回表后过滤。**要让联合索引稳定生效，条件要写成能让它明显更优的形式**，比如把 city 放范围、或建覆盖索引。

**索引条件下推（ICP）**：`Extra=Using index condition` 表示 age 的判断在索引层就做了，不回表；`Using where` 才是回表后再过滤。`city LIKE '北%' AND age>30` 里 city 是范围，age 不能用于定位，只能靠 ICP 过滤。

### 4.3 排序与索引

| 查询 | 计划 | 结论 |
|---|---|---|
| `WHERE city='北京' ORDER BY age LIMIT 10` | `ref idx_city_age` `rows=2000`，无 filesort | city 等值后，age 天然有序 |
| `WHERE city='北京' ORDER BY created LIMIT 10` | `type=index` `key=idx_created` `rows=49` `Using where` | 优化器改走 idx_created 全索引扫描来避免排序 |
| 同上，去掉 LIMIT | `ref idx_city_age` `rows=2000` `Using filesort` | 数据量大时老老实实 filesort |
| `WHERE city='北京' ORDER BY age DESC, id DESC LIMIT 10` | `ref idx_city_age` `Backward index scan` | 二级索引末尾带主键，整体倒序可反向扫描 |
| `WHERE city='北京' ORDER BY age ASC, id DESC LIMIT 10` | `Using filesort` | 排序方向混用，索引顺序对不上 |

**纠错七："在 B+ 树索引下升降序效率无差异（双向链表结构）"**。前提是**所有排序列的方向与索引一致**（全正序或全倒序）。8.0 的 `Backward index scan` 就是反向扫描叶子链表；一旦方向混用（`age ASC, id DESC`），只能 filesort。

### 4.4 索引失效清单：每一条都有 EXPLAIN 编号

| 场景 | 实测结果 | 为什么 |
|---|---|---|
| `YEAR(created) = 2024` | `ALL` `rows=9871` | 对索引列做函数运算，必须逐行算 |
| `created >= '2024-01-01' AND created < '2025-01-01'` | `ALL` `rows=9871` `filtered=49.99` | 范围覆盖全表，优化器觉得全扫更便宜 |
| 同上缩到一个月 `2024-03-01 ~ 2024-04-01` | `range idx_created key_len=3 rows=868` `Using index condition` | 范围小，走索引 |
| `name LIKE '%1%'` | `ALL` | 前导 `%` 无法定位 |
| `name LIKE 'user_1%'` | `ALL` | 非前导模糊，但 name 根本没索引 |
| `phone = 13800000100`（传数字） | `ALL` `rows=9871` `filtered=10` | varchar 列传数字，发生隐式类型转换，相当于对列做函数 |
| `phone = '13800000100'`（传字符串） | `const uk_phone key_len=82 rows=1` | 类型一致 |
| `age + 1 = 26` | `ALL` | 列上做运算 |
| `age != 25` | `ALL` `rows=9871` `filtered=98.77` | 取反后选择率太高 |
| `age IS NOT NULL` | `ALL` `rows=9871` | 几乎全非空，全扫更便宜 |
| `age=28 OR phone='13800000100'` | `index_merge` `Using union(idx_age,uk_phone)` `rows=251` | 两列各有索引，索引合并 |
| `age=28 OR name='user_100'` | `ALL` | OR 里有一列没索引，整体退化 |
| `SELECT * FROM t_user WHERE name='user_100'` | `EXPLAIN ANALYZE`：Table scan `actual rows=10000`，总耗时 4.95ms | 全表扫，1 万行也就几毫秒，数据量大才致命 |

另外在 `t_conv(code VARCHAR(10), KEY idx_code(code))` 上的对比更直观：

```text
EXPLAIN SELECT * FROM t_conv WHERE code = 1;    -- type=index  key=idx_code  rows=3  Using where; Using index
EXPLAIN SELECT * FROM t_conv WHERE code = '1';  -- type=ref    key=idx_code  key_len=43  ref=const  rows=1
```

传数字时只能全索引扫描（`type=index`），传字符串才是 `ref`。

### 4.5 索引怎么建

- **高选择率的列放前面**：`(city, age)` 里 city 基数 5、age 基数 40，但 city 单列能过滤 80%，联合起来才能精确到个位；顺序按查询模式定，等值列在前、范围列在后；
- **尽量覆盖**：高频查询只取少数字段时，建联合覆盖索引，避免回表；
- **别建太多**：每个二级索引都要随 INSERT/UPDATE/DELETE 同步维护，写入放大；`t_user` 上 4 个二级索引，改一行要改 4 棵 B+ 树；
- **主键用自增**：随机主键（UUID）会导致页分裂和随机 IO；
- **长字符串用前缀索引**：`KEY idx_name (name(10))`，用 `key_len` 能看到前缀长度；
- **外键列必须有索引**，InnoDB 会自动建，但显式命名便于排查。

## 五、视图：存的是一条 SELECT

### 5.1 视图不存数据

![视图：存的是一条 SELECT，不是数据](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222215753147.png)

```sql
CREATE VIEW v_student_score AS
SELECT st.sid, st.sname, st.gender, c.cname, sc.number,
       CASE WHEN sc.number >= 60 THEN '及格' ELSE '不及格' END AS passed
FROM student st
JOIN score sc ON sc.student_id = st.sid
JOIN course c ON c.cid = sc.course_id;
```

实测三件事：

1. **视图不存数据**：`information_schema.TABLES` 里 `v_student_score` 的 `ENGINE=NULL`、`TABLE_ROWS=NULL`；基表 `score` 改一条，视图立刻能看到（把 sid=1 改成 100 再改回 90）。
2. **视图被合并（MERGE）进外层查询**：`EXPLAIN SELECT * FROM v_student_score WHERE sid = 1` 直接展开成三表 JOIN——`st` const、`sc` ref `uk_student_course`、`c` eq_ref `PRIMARY`；`SHOW WARNINGS` 的 1003 就是改写后的 SQL。
3. **视图权限独立**：DCL 实验里建了 `reader` 用户，只 `GRANT SELECT ON sql_blog.v_student_public`：

```text
reader 查 v_student_public        -> 成功（sid, sname, gender, class_id，看不到 phone）
reader 查 sql_blog.student        -> ERROR 1142: SELECT command denied ... for table 'student'
reader 查 v_student_score         -> ERROR 1142（没授权的视图也查不了）
reader 执行 UPDATE v_student_public -> ERROR 1142
```

这就是"隐藏敏感列"的完整做法：视图只暴露非敏感列，再把基表权限收走。仅建视图不收回基表权限是挡不住的。

### 5.2 视图的四个用途

| 用途 | 做法 | 本次验证 |
|---|---|---|
| 隐藏敏感数据 | 视图去掉 phone 列，只授视图权限 | reader 查基表 1142 |
| 简化复杂查询 | 多表 JOIN + CASE 封装成视图 | 52 行结果一条 SELECT 取回 |
| 表拆分透明 | 学生表超 2000 万行拆成 `student` + `t_student_archive`，用 `UNION ALL` 视图合并 | `v_students_all` 返回 18 行（16 + 2） |
| 逻辑重构 | 表结构变更时应用只改视图定义 | — |

### 5.3 视图能不能改？分情况

**纠错八："视图是虚拟表，不能增删改"** 太绝对。MySQL 的视图可更新性分三档，全部实测过：

| 视图类型 | 能否改 | 实测 |
|---|---|---|
| 单表简单视图（无聚合、DISTINCT、GROUP BY） | INSERT / UPDATE / DELETE 都可以 | `UPDATE v_student_public SET sname='谢小二' WHERE sid=1` 成功 |
| 多表连接视图 | **只改一张基表的列可以**；同时改两张基表报 1393；DELETE 报 1395 | `UPDATE v_student_score SET number=60 WHERE sid=1` 影响 3 行；`SET number=61, sname='谢小二'` → `1393: Can not modify more than one base table through a join view`；`DELETE` → `1395: Can not delete from join view` |
| 含聚合 / GROUP BY / DISTINCT / UNION / 派生表 | 不可更新 | 无 INSERT/UPDATE 权限 |

连接视图的 UPDATE 能成功是因为它只改了 `score` 一张基表；这个行为很容易误伤，生产里别依赖。

### 5.4 WITH CHECK OPTION：写进去的数据必须留在视图里

```sql
CREATE OR REPLACE VIEW v_cpp_students AS
SELECT sid, student_id, course_id, number FROM score
WHERE course_id = 1
WITH CHECK OPTION;

INSERT INTO v_cpp_students(student_id, course_id, number) VALUES (16, 1, 77);  -- 成功
INSERT INTO v_cpp_students(student_id, course_id, number) VALUES (16, 2, 77);  -- ERROR 1369
UPDATE v_cpp_students SET course_id = 2 WHERE student_id = 16;                 -- ERROR 1369
```

`1369: CHECK OPTION failed 'sql_blog.v_cpp_students'`。不加 `WITH CHECK OPTION` 时，插进去的 `course_id=2` 会从视图里"消失"（因为视图只查 course_id=1），这是很多业务灵异事件的来源。

## 六、存储过程：把逻辑放进数据库

### 6.1 先过 DELIMITER 这一关

存储过程体里有分号，客户端默认遇到 `;` 就发给服务器，所以要用 `DELIMITER //` 把语句结束符临时换掉，`END //` 后再 `DELIMITER ;` 换回来。**DELIMITER 是 mysql 客户端指令，不是 SQL 语句**，在 JDBC/驱动里不能这么写（驱动有自己的方式）。笔记里没提这一点，照抄会直接语法错误。

### 6.2 IN / OUT 参数

```sql
DELIMITER //
CREATE PROCEDURE p_student_avg(IN p_sid INT UNSIGNED, OUT p_avg DECIMAL(5,2), OUT p_cnt INT)
BEGIN
  SELECT AVG(number), COUNT(*) INTO p_avg, p_cnt
  FROM score WHERE student_id = p_sid;
END //
DELIMITER ;

CALL p_student_avg(1, @avg, @cnt);   -- 85.00, 3
CALL p_student_avg(16, @avg, @cnt);  -- 60.00, 2
CALL p_student_avg(999, @avg, @cnt); -- NULL, 0
```

查不存在的学生时 `AVG` 返回 NULL、`COUNT` 返回 0——这是 SQL 聚合的默认行为，业务里要自己判空。

### 6.3 分支：IF / ELSEIF

```sql
CREATE PROCEDURE p_grade(IN p_score DECIMAL(5,2), OUT p_level VARCHAR(10))
BEGIN
  IF p_score IS NULL THEN SET p_level = '缺考';
  ELSEIF p_score >= 90 THEN SET p_level = '优秀';
  ELSEIF p_score >= 80 THEN SET p_level = '良好';
  ELSEIF p_score >= 60 THEN SET p_level = '及格';
  ELSE SET p_level = '不及格';
  END IF;
END
```

实测：92→优秀、85→良好、59.5→不及格、NULL→缺考。注意 `IF p_score IS NULL` 要放最前面，否则 NULL 走不进任何比较分支。

### 6.4 游标 + LOOP：取平均分前 3 名

游标四步：`DECLARE cur CURSOR FOR ...` → `OPEN` → 循环 `FETCH ... INTO` → `CLOSE`；退出条件用 `DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_done = 1`。

```sql
DECLARE cur CURSOR FOR
  SELECT st.sid, st.sname, AVG(sc.number)
  FROM student st JOIN score sc ON sc.student_id = st.sid
  GROUP BY st.sid, st.sname
  ORDER BY AVG(sc.number) DESC, st.sid;
DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_done = 1;

OPEN cur;
read_loop: LOOP
  FETCH cur INTO v_sid, v_sname, v_avg;
  IF v_done = 1 THEN LEAVE read_loop; END IF;
  SET v_i = v_i + 1;
  IF v_i <= p_n THEN INSERT INTO tmp_rank VALUES (v_i, v_sid, v_sname, v_avg); END IF;
END LOOP;
CLOSE cur;
```

`CALL p_rank_top(3)` 实测：

| rank_no | sid | sname | avg_score |
|---|---|---|---|
| 1 | 10 | 王二 | 91.25 |
| 2 | 15 | 蒋七 | 87.50 |
| 3 | 5 | 钱七 | 86.50 |

游标适合"逐行做有状态的处理"；纯查询排名用 `RANK()` 窗口函数或直接 `ORDER BY ... LIMIT` 更省事，游标是最后手段。

### 6.5 异常处理 + 事务：失败自动回滚

```sql
CREATE PROCEDURE p_add_score(IN p_sid INT UNSIGNED, IN p_cid INT UNSIGNED, IN p_num DECIMAL(5,2))
BEGIN
  DECLARE EXIT HANDLER FOR SQLEXCEPTION
  BEGIN
    ROLLBACK;
    RESIGNAL;
  END;
  START TRANSACTION;
  INSERT INTO score(student_id, course_id, number) VALUES (p_sid, p_cid, p_num);
  COMMIT;
END
```

实测：

```text
CALL p_add_score(16, 1, 77);   -> 成功，score 里多一行 (16, 1, 77.00)
CALL p_add_score(16, 4, 120);  -> ERROR 3819: Check constraint 'chk_score_number' is violated.
CALL p_add_score(16, 1, 88);   -> ERROR 1062: Duplicate entry '16-1' for key 'score.uk_student_course'
```

`EXIT HANDLER` 捕获 `SQLEXCEPTION` 后先 `ROLLBACK` 再 `RESIGNAL`，调用方拿到的还是原始错误码，不会"吞异常"。

### 6.6 存储过程 vs 应用层 vs 预处理

| 维度 | 存储过程 | 应用层拼接 SQL | 预处理语句 |
|---|---|---|---|
| 执行位置 | 数据库内 | 应用 → 网络 → 数据库 | 数据库（服务端预编译） |
| 防注入 | 取决于过程内写法 | 差（拼接） | 好（参数只当值） |
| 版本管理 / 调试 | 难，藏在库里 | 容易 | 容易 |
| 迁移 / 扩展 | 绑定数据库，难分库 | 无绑定 | 无绑定 |
| 适用 | 强一致、批量、就近计算 | 常规业务 | 所有参数化查询 |

预处理语句的实测（`10_prepare.sql`）：

```sql
PREPARE ps_sum FROM 'SELECT ? + ? AS sum_result, ? AS tag';
SET @a = 3, @b = 4, @tag = 'ok';
EXECUTE ps_sum USING @a, @b, @tag;        -- 7, ok
DEALLOCATE PREPARE ps_sum;

PREPARE ps_login FROM 'SELECT sid, sname FROM student WHERE sname = ? AND gender = ?';
SET @name = '王五'' OR ''1''=''1', @gender = '女';
EXECUTE ps_login USING @name, @gender;    -- 0 行；表仍在（16 行）
```

注入串被当成一个普通字符串值，不参与语法解析。存储过程里做动态 SQL 也必须用 `PREPARE ... USING`，别用 `CONCAT` 拼进 SQL 文本。

存储过程、触发器、视图的元数据都在 `information_schema` 里：`SHOW PROCEDURE STATUS WHERE Db='sql_blog'`、`information_schema.ROUTINES`、`SHOW TRIGGERS`、`information_schema.TRIGGERS`、`SHOW CREATE VIEW`。

## 七、触发器：BEFORE / AFTER 与 NEW / OLD

![触发器：BEFORE / AFTER × INSERT / UPDATE / DELETE](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222215749672.png)

### 7.1 语法与时机

触发器只有 `FOR EACH ROW` 一种粒度，时机是 `BEFORE / AFTER` × `INSERT / UPDATE / DELETE` 六种组合。`NEW` 表示新行（INSERT、UPDATE 可用），`OLD` 表示旧行（UPDATE、DELETE 可用）；BEFORE 里可以改 `NEW`，AFTER 里 `NEW` 只读。

### 7.2 三个实战触发器

```sql
-- BEFORE INSERT：清洗 + 校验，失败直接 SIGNAL
CREATE TRIGGER trg_student_bi BEFORE INSERT ON student FOR EACH ROW
BEGIN
  SET NEW.sname = TRIM(NEW.sname);
  IF NEW.phone IS NOT NULL AND NEW.phone NOT REGEXP '^1[0-9]{10}$' THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'phone must be 11 digits starting with 1';
  END IF;
END;

-- AFTER INSERT：写日志
CREATE TRIGGER trg_student_ai AFTER INSERT ON student FOR EACH ROW
BEGIN
  INSERT INTO t_student_log(action, sid, detail)
  VALUES ('INSERT', NEW.sid, CONCAT('新增学生: ', NEW.sname));
END;

-- BEFORE UPDATE：分数变更留痕
CREATE TRIGGER trg_score_au BEFORE UPDATE ON score FOR EACH ROW
BEGIN
  IF NEW.number <> OLD.number THEN
    INSERT INTO t_score_audit(score_sid, student_id, course_id, old_number, new_number, action)
    VALUES (OLD.sid, OLD.student_id, OLD.course_id, OLD.number, NEW.number, 'UPDATE');
  END IF;
END;
```

实测输出：

```text
INSERT INTO student(sname, gender, class_id, phone) VALUES ('  测试生  ', '男', 3, '13800000099');
-> sname 变成 [测试生]，t_student_log 多一行 (INSERT, 17, 新增学生: 测试生)

INSERT ... phone='12345'  -> ERROR 1644 (45000): phone must be 11 digits starting with 1，表里没有这行

UPDATE score SET number = 95 WHERE sid = 1;
-> t_score_audit: (score_sid=1, student_id=1, course_id=1, old=90.00, new=95.00, UPDATE)
```

`SIGNAL SQLSTATE '45000'` 是自定义业务错误的惯用写法，客户端收到 1644 + 自定义 message；`SIGNAL SQLSTATE '45000'` 在 BEFORE 触发器里抛出后，整条语句回滚。

### 7.3 四条边界，全踩过

1. **触发器里不能操作本表**：`trg_student_bi_bad` 里写 `UPDATE student SET sname='x' WHERE sid=NEW.sid`，插入时直接：

```text
ERROR 1442 (HY000): Can't update table 'student' in stored function/trigger because it is
already used by statement which invoked this stored function/trigger.
```

想"改自己"只能在 BEFORE 里改 `NEW` 的字段，不能发 DML 改整行。

2. **外键级联删除不触发子表的 DELETE 触发器**：这是最隐蔽的坑。给 `student` 建了 AFTER INSERT 日志、给 `score` 建了 AFTER DELETE 审计，然后：

```text
INSERT student 99 + score (99, 1, 88)
DELETE FROM score WHERE student_id = 99;   -- 审计表多一行 DELETE
INSERT score (99, 1, 88) 再来一次
DELETE FROM student WHERE sid = 99;        -- 外键 ON DELETE CASCADE 删掉 score 行
SELECT COUNT(*) FROM score WHERE student_id=99;      -- 0
SELECT COUNT(*) FROM t_score_audit WHERE student_id=99; -- 仍然是 1，没有新增 DELETE 记录
```

级联动作由 InnoDB 在外键检查时直接完成，不经过 Server 层的触发器执行路径。审计、同步到 ES/数仓这类逻辑不能依赖子表 DELETE 触发器。

3. **TRUNCATE / LOAD DATA 不触发行级触发器**：TRUNCATE 是 DDL 重建表空间，LOAD DATA 走批量导入路径，都不逐行触发。批量清理数据后"审计表没记录"不是触发器写错了。

4. **同一事件多个触发器**：8.0 起支持 `FOLLOWS` / `PRECEDES` 控制顺序：

```sql
CREATE TRIGGER trg_student_ai2 AFTER INSERT ON student FOR EACH ROW FOLLOWS trg_student_ai
BEGIN
  INSERT INTO t_student_log(action, sid, detail)
  VALUES ('AFTER2', NEW.sid, CONCAT('第二个 AFTER INSERT: ', NEW.sname));
END
```

实测日志顺序：`log_id=3 INSERT 100` → `log_id=4 AFTER2 100`；`information_schema.TRIGGERS` 里 `ACTION_ORDER` 分别是 1 和 2。

### 7.4 什么时候用触发器

适合：强审计（改分留痕）、数据清洗（去空格、统一大小写）、跨表冗余字段同步（同一事务内保证一致）。

不适合：核心交易链路的业务逻辑（隐式执行、排障困难、级联场景漏触发）、需要调用外部服务（触发器里做不了网络 IO）、批量数据修正（逐行触发，性能差）。能用应用层事务 + 明确代码表达的逻辑，就别塞进触发器。

## 八、事务与日志：redo、undo、binlog 与两阶段提交

### 8.1 四类日志各管什么

| 日志 / 结构 | 所在层 | 作用 | 本次实测参数 |
|---|---|---|---|
| undo log | InnoDB | 回滚 + MVCC 版本链 | 存在（回滚、快照读依赖它） |
| redo log | InnoDB | WAL：随机写变顺序写，崩溃恢复 | `innodb_flush_log_at_trx_commit=1` |
| binlog | Server | 主从复制、按时间点恢复 | `log_bin=ON`、`binlog_format=ROW`、`sync_binlog=1` |
| change buffer | InnoDB | 非唯一二级索引的写缓冲，减少随机 IO | — |
| Buffer Pool | InnoDB | 缓存数据页/索引页/undo 页，LRU 管理 | `innodb_buffer_pool_size=134217728`（128MB） |

redo 是物理日志（"某页某偏移改成了什么"），循环写；binlog 是逻辑日志（ROW 格式记每行前后镜像），追加写、不覆盖。

### 8.2 两阶段提交：顺序写错会怎样

![一条 UPDATE 的落盘：redo log 与 binlog 的两阶段提交](https://cdn.jsdelivr.net/gh/foolwei-code/pictureBed@main/images/20261222215726616.png)

一条 UPDATE 的落盘顺序：

1. 执行：改 Buffer Pool 里的页、写 undo，redo 先写进 redo log buffer（脏页不刷盘）；
2. **prepare**：redo log 刷盘，这条 redo 记录标记为 `prepare`；
3. **commit 第一步**：写 binlog 并刷盘（`sync_binlog=1` 时每次提交都刷）；
4. **commit 第二步**：redo log 写 commit 标记，事务提交完成。

**纠错九：笔记写"prepare 阶段写入 redo log 并刷盘、binlog 处于 prepare 状态；commit 阶段写入 binlog 并刷盘，再将 redo log 标记为 commit"**。前半句对，后半句的"binlog 处于 prepare 状态"是错的——binlog 没有 prepare 状态，它是在 commit 阶段一次性写完并刷盘的；prepare 是 redo 记录上的状态。

为什么必须是这个顺序？看三个崩溃点：

| 崩溃时机 | redo 状态 | binlog | 恢复动作 |
|---|---|---|---|
| ② 之前 | 无记录 | 无 | 回滚，无影响 |
| ② 与 ③ 之间 | prepare | 不完整 | 回滚（binlog 没写完，主从都没有） |
| ③ 与 ④ 之间 | prepare | 完整 | **提交**（binlog 已完整，主库必须提交，否则从库多出一条数据） |

如果顺序反了（先写 binlog 再 prepare redo），崩溃在两者之间时主库没有 redo 无法恢复，从库却已经收到 binlog，主从就不一致了。

### 8.3 事务控制实测

```text
@@autocommit = 1        @@transaction_isolation = REPEATABLE-READ

START TRANSACTION;
INSERT INTO t_txn(v) VALUES ('a'); SAVEPOINT sp1;
INSERT INTO t_txn(v) VALUES ('b'); SAVEPOINT sp2;
INSERT INTO t_txn(v) VALUES ('c');
ROLLBACK TO SAVEPOINT sp2;   -- 撤销 c：剩 a, b
ROLLBACK TO SAVEPOINT sp1;   -- 撤销 b：剩 a
COMMIT;                      -- 最终只有 a
```

隔离级别可以在会话级切换：`SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED` 后再查 `@@transaction_isolation` 就是 `READ-COMMITTED`，切回 `REPEATABLE READ` 恢复。四个级别的区别（读未提交 / 读已提交 / 可重复读 / 串行化）对应脏读、不可重复读、幻读，InnoDB 在 RR 下用 MVCC + next-key lock 解决幻读；本次没有开双会话做并发演示，只验证了默认值和会话切换。

binlog 确实在写：`SHOW BINARY LOGS` 看到 `binlog.000004` 到 `binlog.000008`，最新一个已经 1.2MB，`binlog_format=ROW`。

### 8.4 Buffer Pool 与 TiDB 一句话

Buffer Pool 用改进的 LRU 管理页，读页先查内存、不在才读磁盘；写页先改内存并写 redo，脏页由后台线程异步刷盘——这就是"内存只是缓存，磁盘才是持久化"的具体含义。change buffer 让非唯一二级索引的写入先记在内存里，等页被读进来再合并，减少随机 IO。

笔记最后提到"MySQL 计算存储耦合、分布式场景推荐 TiDB"，这个判断成立：MySQL 的 Server 层与引擎层绑定在单机，水平扩展靠分库分表中间件或改造成本高的集群方案；TiDB 把计算与存储拆开、底层用 Raft 做多副本，兼容 MySQL 协议。不过对大多数业务，先把单机索引和事务用对，比选型更值钱。

## 九、动手：脚本目录与实测结果汇总

代码放在服务器 `/root/study/middleware/mysql`（本机副本 `mysql-note/code`）：

```text
/root/study/middleware/mysql
├── README.md
├── 01_schema.sql      # 建库 sql_blog + 5 张表 + 16 学生 / 52 条成绩
├── 02_queries.sql     # 三例题、GROUP_CONCAT、NULL 语义、DECIMAL 对比
├── 03_ddl_dml.sql     # DELETE/TRUNCATE/DROP、约束报错、DDL 隐式提交、utf8=mb3
├── 04_index.sql       # 1 万行 t_user 的 EXPLAIN / EXPLAIN ANALYZE 实验
├── 05_view.sql        # 视图 MERGE、可更新性、CHECK OPTION、UNION 分表透明
├── 06_procedure.sql   # IN/OUT、IF、游标+LOOP、HANDLER+事务+RESIGNAL
├── 07_trigger.sql     # BEFORE/AFTER、NEW/OLD、SIGNAL、1442、级联不触发、FOLLOWS
├── 08_dcl.sql         # reader 用户只授权视图
├── 09_txn.sql         # autocommit、SAVEPOINT、隔离级别、两阶段提交参数
└── 10_prepare.sql     # 预处理语句、参数化防注入、存储过程动态 SQL、1364
```

运行方式（宿主机没有 mysql 客户端，全部进容器）：

```bash
docker exec -i mysql8 mysql --force -uroot -p123456abc \
  --default-character-set=utf8mb4 sql_blog -t < 02_queries.sql 2>&1 | grep -v "Using a password"
```

`--force` 是为了让故意触发报错的演示继续往下跑；`01_schema.sql` 开头 `DROP DATABASE IF EXISTS sql_blog` 会重建库，脚本可重复执行。演示用的 `t_ops`、`t_user`（1 万行）会留在库里，其余演示表、触发器和测试用户都会清理，跑完库里仍是 16 名学生 / 52 条成绩。

关键实测结果汇总：

| 场景 | 结果 |
|---|---|
| 平均分 > 60 的学生 | 10 人（最高 91.25，sid=10） |
| C++高级 vs 音视频 平均分 | 72.30 vs 71.40，差 -0.90 |
| 同时选课程 1 和 2 | 6 人（5,6,7,8,9,10），四种写法结果一致 |
| `1 NOT IN (2, NULL)` | NULL；`sid NOT IN (子查询含 NULL)` 返回 0 行 |
| `COUNT(*)` / `COUNT(phone)` | 16 / 14 |
| DELETE 后自增 | 保留，下一个 id=7；可回滚 |
| TRUNCATE 后自增 | 重置为 1；回滚无效（0 行） |
| DDL 隐式提交 | 事务里的 INSERT 在 CREATE TABLE 后回滚不掉 |
| `utf8` 建库 | 实际是 `utf8mb3`，emoji 报 1366 |
| 主键等值 / 唯一索引等值 | `const` / `const`，`key_len` 4 / 82 |
| 联合索引 city / city+age | `key_len` 82 / 83；默认优化器选了 `idx_age`（cost 67.5 vs 86.1） |
| 覆盖索引 | `Extra=Using index`，不回表 |
| ORDER BY age DESC, id DESC | `Backward index scan`，无 filesort |
| ORDER BY age ASC, id DESC | `Using filesort` |
| 隐式类型转换 `phone = 数字` | `ALL`，`rows=9871` |
| OR 两列各有索引 | `index_merge`，`Using union(idx_age,uk_phone)` |
| 视图元数据 | `ENGINE=NULL`、`TABLE_ROWS=NULL`；EXPLAIN 展开成 3 表 JOIN |
| 连接视图 UPDATE / DELETE | 改一张基表成功（3 行）；改两张 1393；DELETE 1395 |
| WITH CHECK OPTION | 违反条件 1369 |
| reader 只授权视图 | 查视图成功；查基表/其他视图/UPDATE 均 1142 |
| 存储过程游标 | 前 3 名：91.25 / 87.50 / 86.50 |
| 存储过程异常处理 | 非法分数 3819、重复选课 1062，事务回滚后 RESIGNAL |
| 触发器校验 / 留痕 | 手机号非法 1644；改分 90→95 留痕；删除留痕 |
| 触发器改本表 | 1442 |
| 外键级联删除 | 子表成绩 1→0，子表 DELETE 触发器不触发（审计 1→1） |
| FOLLOWS 多触发器 | ACTION_ORDER 1 和 2，日志顺序 3→4 |
| 预处理防注入 | 注入串当参数，0 行，表仍 16 行 |
| 两阶段提交参数 | `log_bin=ON`、`binlog_format=ROW`、`innodb_flush_log_at_trx_commit=1`、`sync_binlog=1` |

## 十、踩坑清单

1. **utf8 不是 utf8mb4**：8.0 里 `utf8` 是 `utf8mb3` 别名，emoji 直接 1366；建库建表一律 `utf8mb4`。
2. **DDL 隐式提交**：事务里混进 `CREATE / TRUNCATE / DROP`，前面的 DML 会被提前提交，回滚不掉。
3. **外键默认 RESTRICT**：不写 `ON DELETE CASCADE` 就不会级联，删父行报 1451；级联删除又不会触发子表 DELETE 触发器。
4. **`NOT IN` 遇 NULL 返回空**：子查询列可能为 NULL 时，用 `NOT EXISTS` 或加 `IS NOT NULL`。
5. **`<>` 漏掉 NULL**：`phone <> 'x'` 不返回 phone 为 NULL 的行，要 `OR phone IS NULL` 或 `NOT (phone <=> 'x')`。
6. **LEFT JOIN 后 WHERE 判右表列**：`WHERE b.number > 0` 会把未匹配的 NULL 行过滤掉，等价于 INNER JOIN；要么用 `IFNULL`，要么把条件下推到 `ON`。
7. **`COUNT(col)` 跳过 NULL**：统计行数用 `COUNT(*)`；`COUNT(DISTINCT col)` 才是不重复非空值个数。
8. **隐式类型转换让索引失效**：varchar 列传数字变全索引扫描；`phone = 13800000100` 与 `phone = '13800000100'` 是两个计划。
9. **索引列上做函数/运算**：`YEAR(created)=2024`、`age+1=26` 都不走索引，改成范围条件。
10. **优化器不总选联合索引**：估算代价接近时它可能选单列索引；用 `FORCE INDEX` 或调整索引/条件验证，别只看"有没有索引"。
11. **`ORDER BY` 方向混用会 filesort**：`age ASC, id DESC` 用不上 `Backward index scan`。
12. **连接视图能 UPDATE 但不能 DELETE**：只改一张基表列可以，改两张 1393，DELETE 1395；生产别依赖。
13. **`WITH CHECK OPTION` 要显式写**：不写的话通过视图插入的数据会从视图里消失。
14. **触发器里不能改本表**：1442；只能在 BEFORE 里改 `NEW.xxx`。
15. **DELIMITER 是客户端指令**：JDBC / 驱动里不能写 `DELIMITER //`，那是 mysql 命令行工具的语法。
16. **两阶段提交别记反**：redo prepare → binlog 刷盘 → redo commit；binlog 没有 prepare 状态。
17. **`EXPLAIN` 的 rows 是估算值**：看真实行数与耗时用 `EXPLAIN ANALYZE`（8.0.18+）。
18. **`SHOW TABLE STATUS` 的 `Auto_increment` 才是下一个值**：DELETE 后它不回落，TRUNCATE 后回 1。

## 十一、小结

把整篇压成一条线：

- **体系结构**：连接层（一连接一线程、poll 多路复用）→ Server 层（解析、成本优化、执行，8.0 无查询缓存）→ 引擎层（InnoDB 聚簇索引 + undo/redo + Buffer Pool）；autocommit 保证单条语句原子性，多语句靠显式事务，DDL 隐式提交。
- **SQL 与约束**：五类语句里 TRUNCATE 是 DDL；NOT NULL/UNIQUE/PK/CHECK/FK 各有错误码（1364/1062/3819/1451）；外键默认 RESTRICT，级联要显式 CASCADE；DELETE 不重置自增、TRUNCATE 重置且不可回滚。
- **查询**：执行顺序 `FROM → WHERE → GROUP BY → HAVING → SELECT → ORDER BY → LIMIT`；NULL 比较出 UNKNOWN，`NOT IN` 遇 NULL 返回空；聚合条件放 HAVING，`IFNULL` 兜 LEFT JOIN，分组计数用 `COUNT(DISTINCT)`。
- **索引**：InnoDB 主键即聚簇索引存整行，二级索引存「索引列 + 主键」需回表，覆盖索引 `Using index` 不回表；联合索引最左前缀，`key_len` 82→83 能看出用了几列；函数、运算、隐式转换、前导 `%` 会让索引失效；优化器按成本选，不按"看起来对不对"选。
- **视图**：存的是一条 SELECT，不存数据，EXPLAIN 直接 MERGE 展开；隐藏敏感列靠"视图 + 收回基表权限"；可更新性分三档，连接视图只改一张基表可以，DELETE 不行，`WITH CHECK OPTION` 保证写入仍满足视图条件。
- **存储过程**：`DELIMITER` 换结束符；IN/OUT 参数、IF/ELSEIF、游标 + HANDLER、EXIT HANDLER 捕获异常后 `ROLLBACK + RESIGNAL`；动态 SQL 用 `PREPARE ... USING`。
- **触发器**：BEFORE 改数据或拦截（`SIGNAL SQLSTATE '45000'`），AFTER 记日志；不能改本表（1442），外键级联不触发，TRUNCATE/LOAD DATA 不触发，多触发器用 `FOLLOWS` 排序。
- **事务与日志**：undo 回滚 + MVCC，redo WAL 保证持久化，binlog 保证复制与恢复；两阶段提交顺序是 redo prepare → binlog 刷盘 → redo commit，三个崩溃点分别对应回滚、回滚、提交。

记住几个数字和错误码：`16 名学生 / 52 条成绩 / 1 万行 t_user`、`72.30 vs 71.40`、`key_len 82 → 83`、`cost 67.5 vs 86.1`、`1364 / 1062 / 3819 / 1451 / 1366 / 1393 / 1395 / 1369 / 1142 / 1644 / 1442`、`log_bin=ON · binlog_format=ROW · innodb_flush_log_at_trx_commit=1 · sync_binlog=1`。下次写一条 SQL，你会清楚它在哪一层、走哪棵索引、失败时报哪个码。
