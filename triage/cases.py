"""Synthetic incident telemetry with paired baseline and incident samples."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Metric:
    label: str
    unit: str
    baseline: float
    current: float


@dataclass(frozen=True)
class Case:
    id: str
    name: str
    symptom: str
    question: str
    metrics: dict[str, Metric]
    records: dict[str, list[tuple[str, str, str]]]


METRICS = {
    "ttft": ("首字延迟 P95", "ms", 310),
    "itl": ("出字间隔 P95", "ms", 32),
    "prefill_queue": ("Prefill 排队 P95", "ms", 68),
    "prefill_gpu": ("Prefill GPU 利用率", "%", 59),
    "input_tokens": ("输入长度 P95", "token", 2300),
    "prefix_hit": ("前缀缓存命中率", "%", 76),
    "decode_kv": ("Decode KV 占用", "%", 64),
    "preemptions": ("请求抢占次数", "/min", 0),
    "transfer": ("KV 传输 P95", "ms", 23),
    "retransmits": ("链路重传", "/min", 5),
}


def telemetry(**changes: float | None) -> dict[str, Metric]:
    return {
        key: Metric(label, unit, base, changes.get(key, base))
        for key, (label, unit, base) in METRICS.items()
        if changes.get(key, base) is not None
    }


CASES = {
    item.id: item for item in [
        Case("prefill", "长文流量涌入", "首字明显变慢，开始输出后基本平滑",
             "用户反馈第一句话迟迟出不来。帮我找瓶颈，给出需要人工确认的缓解建议。",
             telemetry(ttft=1460, itl=36, prefill_queue=830, prefill_gpu=96, input_tokens=9800, prefix_hit=71),
             {"worker": [("p_busy", "P 池负载", "两个 P 实例持续接近饱和，长输入分桶排队明显。")]}),
        Case("cache", "发布后前缀缓存失效", "首字延迟上升，GPU 尚有余量",
             "灰度后多轮对话的首字变慢。是流量问题，还是最近发布导致的？",
             telemetry(ttft=1080, itl=34, prefill_queue=145, prefill_gpu=72, prefix_hit=20, input_tokens=2510),
             {"deploy": [("template_change", "灰度发布记录", "14:03 切换系统提示词模板，在固定前缀之前插入每请求变化的时间戳。")]}),
        Case("network", "跨机柜 KV 交接抖动", "P、D 两池利用率平稳，首字延迟上升",
             "PD 分离后部分请求变慢。看看是 GPU 排队，还是 P 到 D 的缓存交接出了问题。",
             telemetry(ttft=930, itl=38, prefill_queue=82, transfer=394, retransmits=168),
             {"fabric": [("cross_rack", "P → D 互联路径", "P 位于 rack-a，D 位于 rack-b。故障窗口与两组共享的上联端口重传峰值重合。")]}),
        Case("decode", "Decode 显存被长会话占满", "首字变化轻微，输出时断时续",
             "用户说回复一开始很快，后面一顿一顿。查一下 Decode 和显存。",
             telemetry(ttft=390, itl=162, prefill_queue=87, decode_kv=97, preemptions=29),
             {"worker": [("d_kv_pressure", "D 池工作负载", "请求因 KV 块不足发生抢占。GPU 计算未满，活跃会话平均长度上升。")]}),
        Case("unknown", "报警后关键采样缺失", "首字变慢，缺少同窗口的诊断数据",
             "有首字延迟报警。请定位瓶颈，证据不足时列出需要补采的信号。",
             telemetry(ttft=1130, itl=None, prefill_queue=None, prefill_gpu=None, input_tokens=None,
                       prefix_hit=None, decode_kv=None, preemptions=None, transfer=None, retransmits=None),
             {}),
    ]
}
