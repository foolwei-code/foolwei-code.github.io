#!/usr/bin/env python3
"""为构建出的每篇文章创建 Gitalk 评论所需的 GitHub Issue。

Gitalk 通过「labels + id」定位每篇文章对应的 Issue，找不到时评论区会显示
「未找到相关的 Issues 进行评论」。这个脚本在每次构建后扫描 public/ 下
带 data-gitalk-id 的页面，为还没有 Issue 的文章补建一个，已存在的跳过。

用法: python3 .github/scripts/init_gitalk_issues.py [public目录]
环境变量: GITHUB_TOKEN, GITHUB_REPOSITORY (Actions 自动提供)
"""
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit

# CI 环境中 stdout/stderr 编码可能是 ASCII，打印中文标题时会抛 UnicodeEncodeError，
# 导致整条部署流程失败。这里强制改为 UTF-8。
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

SITE_DIR = sys.argv[1] if len(sys.argv) > 1 else "public"
TOKEN = os.environ.get("GITHUB_TOKEN")
REPO = os.environ.get("GITHUB_REPOSITORY")
LABEL = "Gitalk"
API = "https://api.github.com"


def api(method, path, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        API + path,
        data=data,
        method=method,
        headers={
            "Authorization": "Bearer " + TOKEN,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "gitalk-issue-bootstrap",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8"))


def read_pages():
    """返回 {gitalk_id: (title, url)}"""
    attr = r'data-gitalk-%s=(?:"([^"]*)"|([^\s>]+))'
    patterns = {k: re.compile(attr % k) for k in ("id", "title", "url")}
    pages = {}
    for root, _dirs, files in os.walk(SITE_DIR):
        for name in files:
            if not name.endswith(".html"):
                continue
            path = os.path.join(root, name)
            with open(path, encoding="utf-8", errors="ignore") as f:
                content = f.read()
            if "data-gitalk-id" not in content:
                continue
            values = {}
            for key, pattern in patterns.items():
                m = pattern.search(content)
                if m:
                    values[key] = html.unescape(m.group(1) or m.group(2))
            if values.get("id") and values.get("url"):
                pages.setdefault(
                    values["id"],
                    (values.get("title", values["url"]), values["url"]),
                )
    return pages


def existing_issues():
    """返回 [(issue, [除 Gitalk 以外的标签名])]"""
    result = []
    page = 1
    while True:
        issues = api(
            "GET",
            f"/repos/{REPO}/issues?labels={LABEL}&state=all&per_page=100&page={page}",
        )
        for issue in issues:
            names = []
            for label in issue.get("labels", []):
                name = label["name"] if isinstance(label, dict) else label
                if name != LABEL:
                    names.append(name)
            result.append((issue, names))
        if len(issues) < 100:
            break
        page += 1
    return result


def main():
    if not TOKEN or not REPO:
        print("缺少 GITHUB_TOKEN / GITHUB_REPOSITORY，跳过创建评论 Issue")
        return 0

    pages = read_pages()
    print(f"构建产物中共有 {len(pages)} 篇文章需要评论区")
    if not pages:
        return 0

    try:
        issues = existing_issues()
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        # 读取已有 Issue 失败时不要中断部署，宁可这次不初始化评论区
        print(f"读取已有评论 Issue 失败，跳过评论 Issue 初始化: {e}")
        return 0
    by_label = {}
    for issue, names in issues:
        for name in names:
            by_label.setdefault(name, issue)

    created = 0
    migrated = 0
    for gid, title, url in pages.items():
        if gid in by_label:
            continue
        # 兼容旧配置：老 issue 的标签是 location.pathname（URL 路径），
        # 找到后把标签换成新的 id，保留原 issue（及其已有评论）。
        old_label = urlsplit(url).path
        old_issue = by_label.get(old_label)
        if old_issue:
            try:
                api(
                    "PATCH",
                    f"/repos/{REPO}/issues/{old_issue['number']}",
                    {"labels": [LABEL, gid]},
                )
            except (urllib.error.HTTPError, urllib.error.URLError) as e:
                body = ""
                if isinstance(e, urllib.error.HTTPError):
                    body = e.read().decode("utf-8", "ignore")
                print(f"迁移失败: {title} ({old_label} -> {gid}): {e} {body}")
                continue
            by_label[gid] = old_issue
            migrated += 1
            print(f"已迁移旧评论 Issue: {title} ({old_label} -> {gid})")
            continue
        try:
            api(
                "POST",
                f"/repos/{REPO}/issues",
                {
                    "title": title,
                    "body": f"{url}\n\n该 Issue 由 Gitalk 自动创建，用于存放本文的评论。",
                    "labels": [LABEL, gid],
                },
            )
            created += 1
            print(f"已创建评论 Issue: {title} ({gid})")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "ignore")
            print(f"创建失败: {title} ({gid}): {e.code} {body}")
        except urllib.error.URLError as e:
            print(f"创建失败: {title} ({gid}): {e}")
    print(f"共创建 {created} 个、迁移 {migrated} 个评论 Issue")
    return 0


if __name__ == "__main__":
    sys.exit(main())
