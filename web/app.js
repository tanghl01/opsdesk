const byId = id => document.getElementById(id);
const model = { cases: [], current: null, result: null, busy: false, snapshot: null };
const metricKeys = ["ttft", "itl", "prefix_hit", "decode_kv"];
const caseMetrics = {
  prefill: ["ttft", "itl", "prefill_queue", "prefill_gpu"],
  cache: ["ttft", "prefix_hit", "prefill_gpu", "input_tokens"],
  network: ["ttft", "prefill_queue", "transfer", "retransmits"],
  decode: ["ttft", "itl", "decode_kv", "preemptions"],
};
const metricNumber = new Intl.NumberFormat("zh-CN");

function element(tag, text, style) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (style) node.className = style;
  return node;
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "请求未完成，请检查输入。");
  return data;
}

function visibleText(id, message) {
  const node = byId(id);
  node.textContent = message;
  node.hidden = !message;
}

function selectView(view) {
  for (const button of document.querySelectorAll("[data-view]")) {
    const selected = button.dataset.view === view;
    button.classList.toggle("chosen", selected);
    if (selected) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
    byId(button.dataset.view).hidden = !selected;
  }
  if (view === "memory") loadMemory();
}

function metricCard(key, value) {
  const card = element("article", "", "metric");
  const emptyNames = { itl: "出字间隔 P95", prefix_hit: "前缀缓存命中率", decode_kv: "Decode KV 占用", ttft: "首字延迟 P95" };
  card.append(element("div", value?.label ?? emptyNames[key], "metric-title"));
  if (!value) {
    card.append(element("div", "—", "metric-value"), element("div", "当前窗口缺少采样", "metric-compare"));
    return card;
  }
  const label = element("div", metricNumber.format(value.current), "metric-value");
  label.append(element("small", value.unit));
  const delta = value.current - value.baseline;
  const deltaText = delta === 0 ? "与基线相同" : (delta > 0 ? "+" : "−") + metricNumber.format(Math.abs(delta))
    + (value.unit === "%" ? " 个百分点" : " " + value.unit);
  const compare = element("div", "", "metric-compare");
  compare.append(element("span", "基线 " + metricNumber.format(value.baseline)), element("span", deltaText, delta ? "delta-alert" : ""));
  const bar = element("div", "", "bar");
  bar.setAttribute("aria-hidden", "true");
  const fill = element("span");
  const baseline = element("i");
  const max = value.unit === "%" ? 100 : Math.max(value.current, value.baseline, 1) * 1.12;
  fill.style.width = (value.current / max * 100) + "%";
  baseline.style.left = (value.baseline / max * 100) + "%";
  bar.append(fill, baseline);
  card.append(label, compare, bar);
  return card;
}

function clearResult() {
  model.result = null;
  byId("result").hidden = true;
  byId("result-empty").hidden = false;
  byId("result-status").hidden = true;
  byId("trace").replaceChildren();
  byId("evidence").replaceChildren();
  byId("trace-count").textContent = "待调查";
  byId("evidence-count").textContent = "待取证";
}

function chooseCase(item) {
  model.current = item;
  for (const button of byId("case-list").children) button.setAttribute("aria-pressed", String(button.dataset.case === item.id));
  byId("case-title").textContent = item.name;
  byId("case-label").textContent = item.imported ? "本地快照" : "演练数据";
  byId("window").textContent = item.imported ? "导入窗口" : "模拟窗口 · 15 分钟";
  byId("case-symptom").textContent = item.symptom;
  byId("question").value = item.question;
  const keys = caseMetrics[item.id] ?? metricKeys;
  byId("metrics").replaceChildren(...keys.map(key => metricCard(key, item.metrics[key])));
  clearResult();
  visibleText("run-error", "");
  selectView("workbench");
}

function renderResult(result) {
  model.result = result;
  byId("result").hidden = false;
  byId("result-empty").hidden = true;
  const labels = { supported: "证据支持", multiple: "多项瓶颈", insufficient: "证据不足" };
  visibleText("result-status", labels[result.status]);
  byId("result-status").classList.toggle("insufficient", result.status === "insufficient");
  byId("result-title").textContent = result.summary;
  byId("recommendations").replaceChildren(...result.recommendations.map(text => element("li", text)));
  visibleText("unverified", result.unverified.length ? "待查线索 " + result.unverified.join("、") : "");
  const recalled = result.memory[0];
  visibleText("recalled", recalled ? "已确认过的历史记录 " + recalled.summary + (recalled.note ? " · " + recalled.note : "") : "");
  byId("note").value = "";
  byId("approve-button").disabled = false;
  visibleText("approve-status", "");

  const indexed = new Map();
  const sorted = [...result.evidence].sort((a, b) => Number(result.citations.includes(b.id)) - Number(result.citations.includes(a.id)));
  for (const source of sorted) {
    const detail = element("details");
    detail.tabIndex = -1;
    const title = element("summary", source.title);
    title.append(element("span", source.id, "ref"));
    const value = source.kind === "metric"
      ? "当前 " + source.current + " " + source.unit + " · 基线 " + source.baseline + " " + source.unit : source.detail;
    detail.append(title, element("p", value));
    indexed.set(source.id, detail);
  }
  byId("evidence").replaceChildren(...indexed.values());
  byId("evidence-count").textContent = indexed.size + " 条记录";
  byId("citations").replaceChildren(...result.citations.map(id => {
    const button = element("button", id, "cite");
    button.type = "button";
    button.addEventListener("click", () => {
      const detail = indexed.get(id);
      if (detail) {
        detail.open = true;
        detail.focus();
        detail.scrollIntoView({ block: "nearest" });
      }
    });
    return button;
  }));
  byId("trace-count").textContent = result.tool_calls + " 次工具调用";
  byId("trace").replaceChildren(...result.trace.map(step => {
    const item = element("li");
    const line = element("div", "", "trace-head");
    line.append(element("span", step.role, "trace-role"), element("code", step.operation), element("span", step.elapsed_ms + " ms", "time"));
    item.append(line, element("p", step.detail));
    return item;
  }));
}

byId("investigate").addEventListener("submit", async event => {
  event.preventDefault();
  if (model.busy || !model.current) return;
  model.busy = true;
  byId("run").disabled = true;
  byId("run").textContent = "正在调查…";
  byId("snapshot").disabled = true;
  for (const button of byId("case-list").children) button.disabled = true;
  visibleText("run-error", "");
  clearResult();
  try {
    const result = await api("/api/diagnose", { case_id: model.current.id, question: byId("question").value,
      mode: byId("mode").value, snapshot: model.current.imported ? model.snapshot : null });
    renderResult(result);
  } catch (error) {
    visibleText("run-error", error.message);
  } finally {
    model.busy = false;
    byId("run").disabled = false;
    byId("run").textContent = "开始诊断 ↗";
    byId("snapshot").disabled = false;
    for (const button of byId("case-list").children) button.disabled = false;
  }
});

byId("approve").addEventListener("submit", async event => {
  event.preventDefault();
  const run = model.result;
  if (!run) return;
  byId("approve-button").disabled = true;
  try {
    await api("/api/runs/" + run.id + "/approve", { note: byId("note").value });
    if (run === model.result) visibleText("approve-status", "已写入事件记忆。");
  } catch (error) {
    if (run === model.result) {
      byId("approve-button").disabled = false;
      visibleText("approve-status", error.message);
    }
  }
});

function reportRow(title, lines) {
  const row = element("article");
  row.append(element("strong", title), ...lines.map(line => element("span", line)));
  return row;
}

byId("evaluate").addEventListener("click", async () => {
  byId("evaluate").disabled = true;
  byId("eval-report").textContent = "正在重放案例…";
  try {
    const report = await api("/api/evaluate", {});
    byId("eval-title").textContent = "通过 " + report.passed + " / " + report.total;
    byId("eval-report").replaceChildren(...report.cases.map(item => reportRow(
      item.name, [(item.passed ? "通过" : "失败") + " · " + item.actual + " · " + item.tool_calls + " 次工具调用"]
    )));
  } catch (error) {
    byId("eval-report").textContent = error.message;
  } finally {
    byId("evaluate").disabled = false;
  }
});

async function loadMemory() {
  const list = byId("memory-list");
  list.textContent = "读取中…";
  try {
    const data = await api("/api/memory");
    list.replaceChildren(...data.records.map(item => reportRow(item.summary, [
      model.cases.find(example => example.id === item.case_id)?.name ?? "导入快照",
      item.note || "已人工确认",
    ])));
    if (!data.records.length) list.textContent = "还没有确认的事件。可在诊断结果下方确认并记忆。";
  } catch (error) {
    list.textContent = error.message;
  }
}

for (const button of document.querySelectorAll("[data-view]")) {
  button.addEventListener("click", () => selectView(button.dataset.view));
}

function buildCaseButton(item) {
  const button = element("button", item.name, "case-button");
  button.type = "button";
  button.dataset.case = item.id;
  button.addEventListener("click", () => chooseCase(item));
  return button;
}

byId("snapshot").addEventListener("change", async event => {
  const input = event.currentTarget;
  const file = input.files[0];
  if (!file || model.busy) return;
  input.value = "";
  input.disabled = true;
  byId("run").disabled = true;
  visibleText("snapshot-error", "");
  try {
    if (file.size > 65536) throw new Error("快照最大支持 64 KiB。");
    const snapshot = JSON.parse(await file.text());
    const item = { ...await api("/api/snapshot", snapshot), imported: true };
    model.snapshot = snapshot;
    byId("case-list").querySelector("[data-imported]")?.remove();
    const button = buildCaseButton(item);
    button.dataset.imported = "true";
    byId("case-list").append(button);
    chooseCase(item);
  } catch (error) {
    visibleText("snapshot-error", error instanceof SyntaxError ? "请选择有效的 JSON 文件。" : error.message);
  } finally {
    input.disabled = false;
    byId("run").disabled = !model.current;
  }
});

async function init() {
  try {
    const { cases, model_ready: ready } = await api("/api/cases");
    model.cases = cases;
    const modelOption = byId("mode").querySelector("option[value=model]");
    modelOption.disabled = !ready;
    if (ready) modelOption.textContent = "大模型";
    byId("case-list").replaceChildren(...cases.map(buildCaseButton));
    chooseCase(cases[0]);
    byId("run").disabled = false;
  } catch (error) {
    byId("case-title").textContent = "暂时无法加载事件";
    visibleText("run-error", error.message);
  }
}

init();
