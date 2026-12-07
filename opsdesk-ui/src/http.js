export async function api(path, {body, token, signal, keepalive = false, accessKey} = {}) {
  const headers = {'Accept': 'application/json'};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (accessKey) headers['X-OpsDesk-Session'] = accessKey;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch(path, {
    headers, signal, keepalive, cache: 'no-store',
    method: body === undefined ? 'GET' : 'POST',
    body: body === undefined ? undefined : JSON.stringify(body),
  }).catch(cause => {
    if (signal?.aborted || !(cause instanceof TypeError)) throw cause;
    const error = new Error('暂时无法连接工作台。', {cause});
    error.disconnected = true;
    throw error;
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    const failure = new Error(typeof error.detail === 'string' ? error.detail : `请求失败（HTTP ${response.status}）`);
    failure.status = response.status;
    if (response.headers.get('X-OpsDesk-Session-Changed') === '1') failure.sessionChanged = true;
    throw failure;
  }
  return response.json().catch(cause => {
    if (body === undefined || signal?.aborted || !(cause instanceof TypeError || cause instanceof SyntaxError)) throw cause;
    const error = new Error('工作台回应不完整，提交结果尚未确认。', {cause});
    error.disconnected = true;
    throw error;
  });
}

export function isTemporaryConnectionError(error) {
  return error.disconnected === true || [502, 503, 504].includes(error.status);
}

export function downloadJson(name, payload) {
  const href = URL.createObjectURL(new Blob([JSON.stringify(payload, null, 2) + '\n'], {type: 'application/json'}));
  const link = document.createElement('a');
  link.href = href;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(href), 1000);
}
export function statusMessage(result) {
  if (!result) return '尚未测试指标';
  if (result.state === 'ready') return '只读查询通过 · 找到目标指标';
  if (result.state === 'denied') return `权限不足 · HTTP ${result.status}`;
  if (result.state === 'empty') return '连接成功 · 当前没有该 job 的抓取序列';
  if (result.status === 404) return '查询接口不存在 · 请核对主机基址、租户路径和 /api/v1/query';
  if (result.status) return '指标接口返回 HTTP ' + result.status + ' · 请核对网关或数据源状态';
  if (result.reason === 'timeout') return '指标查询超时 · 请核对网络和后端响应';
  if (result.reason === 'connect') return '连接失败 · 请核对主机、端口和 TLS 证书';
  return '未取得可用响应 · 检查数据源和网络';
}
