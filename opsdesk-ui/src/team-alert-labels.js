const reasons = {
  matched: '按当前目录可唯一归属',
  unmatched: '未匹配服务',
  saved_labels_incomplete: '保存的标签不足以按当前规则匹配',
  ambiguous: '多服务匹配',
  scope_missing: '缺少范围标签',
  scope_conflict: '范围标签冲突',
  identity_conflict: '重试通知与原告警标签不一致',
  resolution_conflict: '恢复通知与原告警标签或范围不一致',
  firing_after_resolution: '实例恢复后的迟到触发',
  duplicate_resolved: '重复恢复通知',
  invalid: '状态或开始时间无效',
  test: '平台测试通知',
  body_too_large: '报文过大',
  invalid_json: '无法解析报文 JSON',
  invalid_envelope: '告警列表或截断数格式无效',
};

export const routeReason = code => reasons[code] || '待核对';
export const reasonCounts = receipt => Object.entries(receipt?.reasons || {}).map(([code, count]) =>
  routeReason(code) + ' ' + count).join(' · ');
