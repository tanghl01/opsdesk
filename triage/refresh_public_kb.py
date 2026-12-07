"""Build the packaged knowledge excerpts from pinned, licensed upstream Markdown."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from urllib.request import urlopen

from .knowledge_text import clean_excerpt, split_front_matter

KUBERNETES = ("kubernetes/website", "1ca71da6203269e1e553a1c80e9e879a4bc31d29", "Kubernetes 官方文档")
OPENTELEMETRY = ("open-telemetry/opentelemetry.io", "3145e903e18b197a3187f08d934d498a01bfd96b", "OpenTelemetry 官方文档")
KUBE_PATH = "content/zh-cn/docs/tasks/"
OTEL_PATH = "content/en/docs/collector/"
SOURCES = (
    (KUBERNETES, KUBE_PATH + "debug/debug-application/debug-pods.md", "Pod 故障排查", "kubernetes", "Pod Pending CrashLoopBackOff ImagePullBackOff 重启"),
    (KUBERNETES, KUBE_PATH + "debug/debug-application/debug-init-containers.md", "Init 容器排查", "kubernetes", "InitContainer 初始化 init 容器"),
    (KUBERNETES, KUBE_PATH + "debug/debug-application/debug-service.md", "Service 与端点排查", "kubernetes", "EndpointSlice Service IP 端点 服务端口"),
    (KUBERNETES, KUBE_PATH + "debug/debug-application/debug-statefulset.md", "StatefulSet 排查", "kubernetes", "StatefulSet 有状态 卷 副本 启动顺序"),
    (KUBERNETES, KUBE_PATH + "debug/debug-application/determine-reason-pod-failure.md", "Pod 终止原因", "kubernetes", "OOMKilled 容器退出 终止消息"),
    (KUBERNETES, KUBE_PATH + "debug/debug-cluster/monitor-node-health.md", "节点健康与 Node Problem Detector", "availability", "NodeNotReady 节点异常 内核 OOM"),
    (KUBERNETES, KUBE_PATH + "debug/debug-cluster/resource-metrics-pipeline.md", "Metrics Server 资源采集", "monitoring", "metrics-server metrics api kubectl top kubelet"),
    (KUBERNETES, KUBE_PATH + "debug/debug-cluster/resource-usage-monitoring.md", "容器资源用量监控", "cpu", "CPU memory cAdvisor 容器指标"),
    (KUBERNETES, KUBE_PATH + "administer-cluster/dns-debugging-resolution.md", "集群 DNS 解析排查", "dns", "CoreDNS DNS SERVFAIL NXDOMAIN resolv.conf"),
    (KUBERNETES, KUBE_PATH + "administer-cluster/kubeadm/kubeadm-certs.md", "kubeadm 集群证书排查", "tls", "kubeadm check-expiration 证书 TLS 到期"),
    (OPENTELEMETRY, OTEL_PATH + "troubleshooting.md", "Collector 故障排查", "monitoring", "OpenTelemetry Collector OTLP dropped spans exporter receiver"),
    (OPENTELEMETRY, OTEL_PATH + "resiliency.md", "Collector 发送队列与重试", "monitoring", "OpenTelemetry Collector sending_queue exporter retry WAL 遥测丢失"),
    (OPENTELEMETRY, OTEL_PATH + "internal-telemetry.md", "Collector 内部遥测", "monitoring", "OpenTelemetry Collector otelcol exporter receiver 指标"),
    (OPENTELEMETRY, OTEL_PATH + "scaling.md", "Collector 容量与背压", "monitoring", "OpenTelemetry Collector queue capacity backpressure 队列 饱和"),
)
SKIP_SECTIONS = re.compile(
    r"^(?:before you begin|prerequisites?|next steps|what's next|see also|feedback|example|安装|开始之前|"
    r"准备开始|准备工作|接下来|另请参见|参阅|示例|参考|部署|手动续订|续订|轮换|生成|启用|禁用|"
    r"重启|删除|清理|configuration examples?|windows service)", re.I)
HEADINGS = re.compile(r"^#{2,5}[ \t]+(.+?)[ \t]*#*[ \t]*$", re.MULTILINE)
SECTION_FILTERS = {
    "kubeadm-certs.md": re.compile(r"证书过期和管理|外部 CA 模式|kubelet.conf"),
    "monitor-node-health.md": re.compile(r"问题守护程序|导出器|建议和限制"),
    "internal-telemetry.md": re.compile(r"Prometheus endpoint|Types of internal|observable|prefix|suffix|"
                                        r"Lists of internal|Additional.*metrics|Queue length|Receive failures|Data flow", re.I),
}


def extract(entry):
    (repo, revision, source), path, topic, domain, tags = entry
    with urlopen(f"https://raw.githubusercontent.com/{repo}/{revision}/{path}", timeout=30) as response:
        text = response.read(300_001)
    if len(text) > 300_000:
        raise ValueError(f"Unexpected documentation size: {path}")
    _, markdown = split_front_matter(text.decode("utf-8"))
    cleaned = clean_excerpt(markdown)
    headings = list(HEADINGS.finditer(cleaned))
    url = f"https://github.com/{repo}/blob/{revision}/{path}"
    source_docs = []
    for index, heading in enumerate(headings):
        section = re.sub(r"\s*\{#[^}]+\}\s*$", "", heading[1]).strip()
        include = SECTION_FILTERS.get(Path(path).name)
        if not section or SKIP_SECTIONS.match(section) or (include and not include.search(section)):
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(cleaned)
        paragraphs = []
        size = 0
        for paragraph in re.split(r"\n\s*\n", cleaned[heading.end():end].strip()):
            paragraph = paragraph.strip()
            if not paragraph or size + len(paragraph) > 1120:
                continue
            size += len(paragraph) + 2
            paragraphs.append(paragraph)
        if size < 110:
            continue
        body = "\n\n".join(paragraphs)
        identity = sha256(f"{path}\n{section}\n{body}".encode()).hexdigest()[:18]
        source_docs.append({"id": f"RB-PUBLIC-{identity}", "domain": domain, "title": f"{topic} · {section}",
                            "tags": tags, "body": body, "action": "", "url": url, "source": source,
                            "license": "CC-BY-4.0", "license_url": "https://creativecommons.org/licenses/by/4.0/",
                            "adaptation": "按章节摘录，去除网页模板、示例代码和导航。"})
    return source_docs


def main():
    seen = set()
    documents = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for excerpts in pool.map(extract, SOURCES):
            for item in excerpts:
                body_key = re.sub(r"\s+", "", item["body"]).casefold()
                if body_key not in seen:
                    documents.append(item)
                    seen.add(body_key)
    if len(documents) < len(SOURCES):
        raise ValueError("Too few usable sections to replace the packaged index.")
    target = Path(__file__).with_name("ops_runbooks_public.json")
    target.write_text(json.dumps(documents, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(documents)} excerpts from {len({doc['url'] for doc in documents})} source documents")


if __name__ == "__main__":
    main()
