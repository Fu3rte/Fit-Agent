import argparse
import html
import json
from pathlib import Path

from evaluation._reporting import read_json
from evaluation.dataset import DatasetError, load_for_evaluation, load_for_review
from evaluation.input_audit import AuditReport, audit_dataset

STYLE = (
    'body{font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;background:#f7f7f5;color:#1f2328;margin:0;padding:32px 40px;line-height:1.6}'
    'h1{font-size:24px;margin:0 0 4px}h2{font-size:19px;margin:36px 0 12px;padding-bottom:6px;border-bottom:1px solid #d8d8d4}h3{font-size:15px;margin:0 0 6px}'
    'table{border-collapse:collapse;width:100%;background:#fff;font-size:13px;margin:8px 0 16px}'
    'th,td{border:1px solid #dcdcd8;padding:6px 8px;text-align:left;vertical-align:top}th{background:#efefec;font-weight:600}'
    'pre{background:#fff;border:1px solid #dcdcd8;padding:12px;overflow-x:auto;font-size:12px;line-height:1.5;margin:6px 0 12px;white-space:pre-wrap;word-break:break-word}'
    'article{background:#fff;border:1px solid #dcdcd8;padding:14px 16px;margin:12px 0}.meta{font-size:12px;color:#57606a;margin-bottom:6px}'
    '.old{background:#fff4f4}.new{background:#f2fbf4}.flag{color:#8a1f11;font-weight:600}code{background:#efefec;padding:1px 4px;font-size:12px}'
)

def _escape(value: str) -> str:
    return html.escape(value, quote=True)

def _json_block(value) -> str:
    return f"<pre>{_escape(json.dumps(value, ensure_ascii=False, indent=2))}</pre>"

def _table(headers: list[str], rows: list[list[str]], classes: list[str] | None = None) -> str:
    head = "".join(f"<th>{_escape(item)}</th>" for item in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"

def _cell(value) -> str:
    return '<span class="meta">null</span>' if value is None else _escape(str(value))

def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False)

def _review_summary(dataset) -> str:
    review, counts, identity = dataset.review, dataset.review["counts"], dataset.identity()
    file_rows = "<br>".join(f"{_escape(k)}: <code>{_escape(v)}</code>" for k, v in identity["files"].items())
    q, rc, rel = review["quotas"], review["review_counts"], review["release"]
    return _table(["项目", "值"], [
        ["数据版本", _escape(dataset.version)],
        ["版本目录", f"<code>{_escape(identity['version_dir'])}</code>"],
        ["manifest SHA-256", f"<code>{dataset.manifest_sha256}</code>"],
        ["数据文件 SHA-256", file_rows],
        ["manifest 内容清单摘要（当前计算值）", f"<code>{dataset.content_sha256}</code>"],
        ["corpus 内容身份", f"<code>{dataset.corpus_sha256}</code>"],
        ["数量", "corpus {corpus} / queries {queries} / qrels {qrels} / scenarios {scenarios} / assets {assets}".format(**counts)],
        ["配额", f"用途 {_dump(q['purposes'])}；无答案 {_dump(q['expect_empty'])}；场景类别 {_dump(q['scenario_categories'])}"],
        ["审阅状态", f"queries {_dump(rc['queries'])}；qrels {_dump(rc['qrels'])}；scenarios {_dump(rc['scenarios'])}"],
        ["release", f"status={_escape(rel['status'])}；content_sha256={_escape(str(rel['content_sha256']))}"],
        ["审阅入口", f"load_for_review 通过，未就绪项 {len(review['issues'])} 条（逐条审批与发布批准未完成）"],
    ])

def _formal_entry(dataset) -> str:
    try:
        load_for_evaluation(dataset.version_dir)
    except DatasetError:
        issues = dataset.review["issues"]
        return f"<p>正式评测入口 load_for_evaluation 拒绝当前草稿，未就绪项 {len(issues)} 条，首项：{_escape(issues[0]) if issues else '无'}</p>"
    return '<p class="flag">正式评测入口未拒绝当前数据。</p>'

def _audit_section(report: AuditReport) -> str:
    rows = [[_escape(k), _escape(str(v))] for k, v in report.coverage.items()]
    rows.extend([["动作目录 ID 数量", _escape(str(report.catalog_size))], ["命中项", _escape(str(len(report.findings)))]])
    table = _table(["检查对象", "数量"], rows)
    if not report.findings:
        return table
    return table + _table(
        ["定位", "字段", "类型", "命中值", "上下文"],
        [[_escape(i.location), _escape(i.field), _escape(i.kind), f"<code>{_escape(i.token)}</code>", _escape(i.context)] for i in report.findings],
    )

def _revision_section(revision: dict) -> str:
    return _table(["文件与行号", "记录 ID", "字段", "修订前", "修订后", "依据"], [
        [f"<code>{_escape(e['file'])}:{e['line']}</code>", f"<code>{_escape(e['record_id'])}</code>",
         f"<code>{_escape(e['field'])}</code>", f'<span class="old">{_escape(e["before"])}</span>',
         f'<span class="new">{_escape(e["after"])}</span>', _escape(e["basis"])]
        for e in revision["entries"]
    ])

def _query_sections(dataset) -> str:
    by_q: dict[str, list[dict]] = {}
    for qrel in dataset.qrels:
        by_q.setdefault(qrel["query_id"], []).append(qrel)
    names = {row["corpus_id"]: row["text"].split("\n")[0] for row in dataset.corpus}
    parts = []
    for n, q in enumerate(dataset.queries, 1):
        qid = q["query_id"]
        qrel_rows = [[f"<code>{_escape(r['corpus_id'])}</code>", _escape(names.get(r["corpus_id"], "")),
                      _escape(str(r["grade"])), _escape(r["rationale"]), _escape(r["review"]["status"])]
                     for r in sorted(by_q.get(qid, []), key=lambda i: i["corpus_id"])]
        eq = _escape(qid)
        parts.append(
            f'<article id="{eq}"><h3>{eq}</h3>'
            f'<p class="meta">JSONL 行号 {n}；用途 {_escape(q["purpose"])}；expect_empty {_escape(str(q["expect_empty"]))}；'
            f'标签 {_escape(", ".join(q["tags"]))}；家族 {_escape(q["family"])}；审阅状态 {_escape(q["review"]["status"])}</p>'
            f'{_json_block(q)}{_table(["corpus_id", "动作名称", "grade", "依据", "审阅状态"], qrel_rows)}</article>'
        )
    return "".join(parts)

def _scenario_sections(dataset) -> str:
    return "".join(
        f'<article id="{_escape(s["scenario_id"])}"><h3>{_escape(s["scenario_id"])}</h3>'
        f'<p class="meta">JSONL 行号 {n}；标签 {_escape(", ".join(s["tags"]))}；家族 {_escape(s["family"])}；'
        f'审阅状态 {_escape(s["review"]["status"])}；附件 {_escape(", ".join(sorted(dataset.attachment_hashes(s))) or "无")}</p>'
        f'{_json_block(s)}</article>'
        for n, s in enumerate(dataset.scenarios, 1)
    )

def _index(dataset) -> str:
    qr = [[f"<code>{n}</code>", f'<a href="#{_escape(q["query_id"])}">{_escape(q["query_id"])}</a>', _escape(q["purpose"])] for n, q in enumerate(dataset.queries, 1)]
    sr = [[f"<code>{n}</code>", f'<a href="#{_escape(s["scenario_id"])}">{_escape(s["scenario_id"])}</a>', _escape(s["tags"][0])] for n, s in enumerate(dataset.scenarios, 1)]
    return _table(["行号", "query_id", "用途"], qr) + _table(["行号", "scenario_id", "主要类别"], sr)

def render(version_dir: Path, revision_path: Path | None) -> str:
    dataset = load_for_review(version_dir)
    report = audit_dataset(dataset)
    revision = read_json(revision_path) if revision_path else None
    sections = [
        "<h1>评测数据审阅材料</h1>",
        f'<p class="meta">版本 {_escape(dataset.version)}；由 load_for_review 加载并完成结构、来源、引用、语义与配额校验。</p>',
        "<h2>数据身份与审阅状态</h2>", _review_summary(dataset), _formal_entry(dataset),
        "<h2>用户输入动作标识扫描</h2>", _audit_section(report),
    ]
    if revision is not None:
        sections.extend(["<h2>本次修订清单</h2>", _revision_section(revision)])
    sections.extend(["<h2>索引</h2>", _index(dataset), "<h2>检索请求</h2>", _query_sections(dataset), "<h2>业务场景</h2>", _scenario_sections(dataset)])
    return f'<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><title>评测数据审阅材料</title><style>{STYLE}</style></head><body>{"".join(sections)}</body></html>'

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--revision", type=Path, default=None)
    args = parser.parse_args()
    document = render(args.version_dir, args.revision)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(document, encoding="utf-8")
    dataset = load_for_review(args.version_dir)
    report = audit_dataset(dataset)
    print(f"输出 {args.output}，长度 {len(document)}")
    print(f"覆盖 {report.coverage}，命中 {len(report.findings)}")
    print(f"审阅未就绪项 {len(dataset.review['issues'])}，数量 {dataset.review['counts']}")

if __name__ == "__main__":
    main()
