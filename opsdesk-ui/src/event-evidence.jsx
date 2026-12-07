import React, {useState} from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Container from '@cloudscape-design/components/container';
import CopyToClipboard from '@cloudscape-design/components/copy-to-clipboard';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import Header from '@cloudscape-design/components/header';
import Modal from '@cloudscape-design/components/modal';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Table from '@cloudscape-design/components/table';
import Textarea from '@cloudscape-design/components/textarea';
import Toggle from '@cloudscape-design/components/toggle';

const numbers = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 2});
const value = (number, unit = '') => typeof number === 'number' && Number.isFinite(number) ?
  numbers.format(number) + (unit === '%' ? '%' : unit ? ' ' + unit : '') : '—';
const time = timestamp => timestamp ? new Date(timestamp * 1000).toLocaleString('zh-CN', {hour12: false}) : '—';
const timeRange = (from, to) => from != null && to != null ? time(from) + ' 至 ' + time(to) : '—';
const readLabels = {ready: '已取证', denied: '权限不足', timeout: '查询超时', failed: '读取失败',
  not_configured: '目标配置待检查', empty: '待核实', not_read: '未取证', incomplete: '覆盖不全'};
const windowLabels = {baseline: '基线', current: '故障窗'};
export const investigationIssueLabels = {
  session_expired: '原任务的登录已过期',
  operator_denied: '原任务的操作权限已失效',
  alert_route_changed: '告警路由或自动调查设置已变更',
  alert_window_changed: '收到新告警后已暂停取证',
  scope_changed: '服务范围或验收规则已变更',
  source_changed: '数据源与原调查的范围不一致',
  source_unavailable: '取证数据源暂不可用',
  catalog_unavailable: '暂无法读取服务目录',
  worker_requeued: '后台任务中断后正在重排',
  worker_paused: '后台中断时已保留暂停状态',
  worker_exhausted: '后台任务连续中断',
  workflow_failed: '取证步骤中断',
};
const retryGuidance = {
  denied: '核对当前服务的只读账号、租户权限和目标范围，再重试这项查询。',
  not_configured: '在监控接入核对该数据源的地址、凭据和指标配置。',
  timeout: '先检查数据源连通性和查询延迟，再按原窗口重试。',
  failed: '检查数据源或代理的失败日志，再按原窗口重试。',
  empty: '用下方查询和时段核对监控标签、数据保留时间和采样量。',
};

function describeReads(states, includeUnread = false, currentLabel = windowLabels.current) {
  return Object.entries(states || {}).filter(([, state]) => includeUnread || state !== 'not_read')
    .map(([window, state]) => (window === 'current' ? currentLabel : windowLabels[window]) +
      ' ' + (readLabels[state] || '待核实')).join(' · ');
}

function dashboardLink(dashboard, job, start, end) {
  try {
    if (!dashboard || start == null || end == null) return undefined;
    const url = new URL(dashboard, window.location.origin);
    if (!['http:', 'https:'].includes(url.protocol)) return undefined;
    url.searchParams.set('from', String(Math.round(start * 1000)));
    url.searchParams.set('to', String(Math.round(end * 1000)));
    url.searchParams.set('var-job', job);
    return url.href;
  } catch { return undefined; }
}

function Windows({detail, dashboard, record}) {
  const {investigation: run, verification, verification_progress: progress} = detail;
  const end = run?.anchor ?? record?.end ?? detail.anchor;
  const start = run ? run.anchor - run.window_seconds : record?.start;
  const baselineEnd = run ? run.anchor - run.baseline_offset_seconds : record?.baseline_end;
  const baselineStart = run ? baselineEnd - run.window_seconds : record?.baseline_start;
  const verificationRow = verification?.evidence?.[0];
  const href = dashboardLink(dashboard, detail.job, start, end);
  return <Container header={<Header variant="h2" actions={href && <Button href={href} target="_blank" iconName="external">
    在 Grafana 看故障窗</Button>}>查询时间窗</Header>}>
    <ColumnLayout columns={3} variant="text-grid">
      <div><Box fontWeight="bold">正常基线</Box><Box>{timeRange(baselineStart, baselineEnd)}</Box></div>
      <div><Box fontWeight="bold">故障窗</Box><Box>{timeRange(start, end)}</Box></div>
      <div><Box fontWeight="bold">复测窗</Box><Box>{progress?.anchor && progress.window_seconds
        ? timeRange(progress.anchor - progress.window_seconds, progress.anchor)
        : timeRange(verificationRow?.start, verificationRow?.end)}</Box></div>
    </ColumnLayout>
  </Container>;
}

export function QueryDetail({row, job, dashboard, intakeHref, verification = false, expanded = false}) {
  const target = row.metric_target;
  const sample = row.sample_evidence;
  const priorSample = row.prior_sample_evidence;
  const context = row.diagnostic_context;
  const readStates = [row.read_status, row.instance_read_status, row.instance_sample_status];
  const states = verification ? [...readStates.map(state => state?.current), sample?.read_status?.current] :
    readStates.flatMap(state => Object.values(state || {}));
  const trouble = Object.keys(retryGuidance).find(state => states.includes(state));
  const currentLabel = verification ? '复测窗' : windowLabels.current;
  const link = target?.uses_default_source === false || target?.provider || context ? undefined :
    dashboardLink(dashboard, target?.labels?.job || job, row.start, row.end);
  const targetName = target?.provider === 'zabbix' ? 'Zabbix 主机 ' + target.hostid :
    target?.provider === 'cloudwatch' ? ['CloudWatch', target.region, target.namespace,
      ...Object.entries(target.dimensions || {}).map(([key, value]) => key + '=' + value)].join(' · ') : target?.id;
  return <ExpandableSection headerText="查询与时间" defaultExpanded={expanded}>
    <SpaceBetween size="xs">
      {target && <Box color="text-body-secondary">{targetName} · {
        Object.entries(target.labels || {}).map(([key, label]) => key + '=' + label).join(' · ')
      }</Box>}
      {row.query && <code>{row.query}</code>}
      {row.baseline_query && row.baseline_query !== row.query && <Box>基线查询 <code>{row.baseline_query}</code></Box>}
      <Box>{timeRange(row.start, row.end)}</Box>
      {verification && row.read_status?.current && <Box>指标读取 · {readLabels[row.read_status.current] || '待核实'}</Box>}
      {row.detail && <Box color="text-body-secondary">{row.detail}</Box>}
      {trouble && <Box>{retryGuidance[trouble]}</Box>}
      {intakeHref && (trouble === 'denied' || trouble === 'not_configured') &&
        <Button href={intakeHref} variant="inline-link">核对当前服务的监控接入</Button>}
      {sample && <SpaceBetween size="xxs">
        <Box>复测样本量 · {sample.title} · {value(sample.current)}</Box>
        {sample.read_status?.current && <Box>样本量读取 · {readLabels[sample.read_status.current] || '待核实'}</Box>}
        {sample.metric_target && <Box color="text-body-secondary">
          {sample.metric_target.id} · {Object.entries(sample.metric_target.labels).map(([key, label]) => key + '=' + label).join(' · ')}
        </Box>}
        {sample.query && <code>{sample.query}</code>}
        <Box>{timeRange(sample.start, sample.end)}</Box>
      </SpaceBetween>}
      {priorSample && <SpaceBetween size="xxs">
        <Box>原调查样本量 · {priorSample.title} [{priorSample.id}]</Box>
        {priorSample.metric_target && <Box color="text-body-secondary">原取证目标 · {priorSample.metric_target.id}</Box>}
        {priorSample.query && <code>{priorSample.query}</code>}
        <Box>基线 {value(priorSample.baseline)} · {timeRange(priorSample.baseline_start, priorSample.baseline_end)}</Box>
        <Box>故障窗 {value(priorSample.current)} · {timeRange(priorSample.start, priorSample.end)}</Box>
        {priorSample.read_status && <Box color="text-body-secondary">{describeReads(priorSample.read_status, true)}</Box>}
      </SpaceBetween>}
      {row.instance_query && <Box>实例查询 <code>{row.instance_query}</code></Box>}
      {row.instance_read_status && <Box>实例读取 · {describeReads(row.instance_read_status, true, currentLabel)}</Box>}
      {row.instance_sample_query && <Box>实例样本量查询 <code>{row.instance_sample_query}</code></Box>}
      {row.instance_sample_status && <Box>实例样本读取 · {describeReads(row.instance_sample_status, true, currentLabel)}</Box>}
      {context && <SpaceBetween size="xxs">
        <Box>可对齐时间的样本 {context.timed_samples}/{context.returned_samples}{context.at_limit && ' · 达到抽样上限'}</Box>
        {context.first_at != null && <Box>样本时间 {timeRange(context.first_at, context.last_at)}</Box>}
        {context.slowest_trace && <Box>最长错误链路 {value(context.slowest_trace.duration_ms, 'ms')}
          {' · 开始于 ' + time(context.slowest_trace.at)}</Box>}
      </SpaceBetween>}
      {link && <Button href={link} target="_blank" iconName="external" variant="inline-link">打开该时段</Button>}
    </SpaceBetween>
  </ExpandableSection>;
}

function needsInstanceRead(row) {
  const tracksInstances = row.instance_read_status || row.instance_sample_status || row.instances ||
    (row.probe === 'http_502' && !row.metric_target?.provider);
  return tracksInstances && Object.keys(windowLabels).some(window => row[window] != null &&
    ((row.instance_read_status?.[window] ? row.instance_read_status[window] !== 'ready' :
      !row.instances?.some(instance => instance[window] != null)) ||
      (row.instance_sample_status && row.instance_sample_status[window] !== 'ready')));
}

export const assessmentStatus = {
  supported: ['warning', '有直接异常信号'],
  mixed: ['warning', '异常与局部反证并存'],
  narrowed: ['info', '局部信号未见恶化'],
  unverified: ['pending', '待核实'],
};
export const gapStatus = {missing: '缺数据', missing_samples: '缺样本数', low_samples: '样本不足'};

function EvidenceLinks({ids, evidence, onOpen}) {
  return ids.length ? [...new Set(ids)].map((id, index) => {
    const row = evidence.get(id);
    return <React.Fragment key={id}>{index > 0 && '、'}
      {row ? <Button variant="inline-link" onClick={() => onOpen(row)}>{row.title} [{id}]</Button> : id}
    </React.Fragment>;
  }) : '—';
}

function Assessments({items, evidence, onOpen}) {
  if (!items.length) return null;
  return <Table items={items} trackBy="domain" header={<Header variant="h2"
    description="异常与反证都对应具体指标。缺测或样本不足的方向继续待核实。">故障方向复核</Header>}
  columnDefinitions={[
    {id: 'direction', header: '方向', cell: row => <>{row.title}
      {row.kind === 'impact' && <Box color="text-body-secondary">用户侧影响</Box>}</>},
    {id: 'status', header: '证据判断', cell: row => {
      const [type, label] = assessmentStatus[row.status];
      return <StatusIndicator type={type}>{label}</StatusIndicator>;
    }},
    {id: 'support', header: '异常信号', cell: row => <EvidenceLinks ids={row.support} evidence={evidence} onOpen={onOpen}/>},
    {id: 'counter', header: '局部反证', cell: row => <EvidenceLinks ids={row.counter} evidence={evidence} onOpen={onOpen}/>},
    {id: 'pending', header: '同期线索与待核实', cell: row => <SpaceBetween size="xs">
      {row.context.length > 0 && <Box>同期线索 · <EvidenceLinks ids={row.context} evidence={evidence} onOpen={onOpen}/></Box>}
      {row.gaps.map(item => <Box key={item.evidence}>{gapStatus[item.reason]} ·
        <EvidenceLinks ids={[item.evidence]} evidence={evidence} onOpen={onOpen}/></Box>)}
      {row.untested_titles.length > 0 && <Box>待核实 · {row.untested_titles.join('、')}</Box>}
      {!row.context.length && !row.untested_titles.length && '—'}
    </SpaceBetween>},
  ]} />;
}

function PlanStep({step, label, evidence, onOpen, onRecord}) {
  if (!step) return null;
  return <SpaceBetween size="xs">
    <Box fontWeight="bold">{label} · {step.title}</Box>
    <Box>{step.action}</Box>
    <Box color="text-body-secondary">执行前核对 · {step.prerequisite}</Box>
    {step.evidence.map(id => {
      const row = evidence.get(id);
      return row && <Box key={id} color="text-body-secondary">
        <EvidenceLinks ids={[id]} evidence={evidence} onOpen={onOpen}/> · {row.source} ·
        {' '}{value(row.baseline, row.unit)} → {value(row.current, row.unit)}
      </Box>;
    })}
    {step.context.length > 0 && <Box color="text-body-secondary">同期线索 ·
      <EvidenceLinks ids={step.context} evidence={evidence} onOpen={onOpen}/></Box>}
    {step.runbook_id && <Box color="text-body-secondary">手册 [{step.runbook_id}]</Box>}
    {onRecord && <Button variant="inline-link" onClick={onRecord}>关联此建议填写记录</Button>}
  </SpaceBetween>;
}

const baselineReadiness = {
  ready: '基线可比', missing: '基线缺数', low_samples: '基线样本不足', missing_threshold: '缺可比阈值',
};
const recheckSampleFloor = row => row.minimum_comparable_samples ?? row.minimum_samples;

const modelIssues = {
  timeout: '超时', rate_limited: '限流', denied: '访问被拒绝', connection_error: '连接失败', api_error: '接口请求失败',
  invalid_output: '输出未通过校验', internal_error: '本地处理失败', budget: '达到调用上限', not_configured: '未配置批准的模型连接',
  invalid_configuration: '模型连接配置无效',
};

function OperatorPlan({plan, execution, evidence, onOpen, onRecovery, onRecordPlan}) {
  if (!plan) return null;
  const selection = execution?.query_selection === 'model' ? '模型参与选查' : '按规则选查';
  const priority = execution?.action_priority === 'model' ? '模型建议的处置顺序已核对' :
    execution?.action_priority === 'rules' ? '处置顺序按现有证据排列' : '证据不足以安排处置顺序';
  return <Container header={<Header variant="h2" description={execution && `${selection} · ${priority}`} actions={onRecovery &&
    <Button onClick={onRecovery}>前往处置及复测</Button>}>处置计划</Header>}>
    <SpaceBetween size="m">
      {execution?.fallbacks?.length > 0 && <Alert type="info">
        {execution.fallbacks.map(issue => {
          const phase = issue.phase === 'action_priority' ? '处置排序' : issue.round ? `第 ${issue.round} 轮选查` : '模型配置';
          return <Box key={[issue.phase, issue.round, issue.outcome].join(':')}>
            {phase} · {modelIssues[issue.outcome] || '调用未完成'}
          </Box>;
        })}
        {execution.recoveries?.map(recovery => <Box key={recovery.phase}>
          {recovery.round ? `第 ${recovery.round} 轮恢复模型选查` : '模型已恢复并参与处置排序'}
        </Box>)}
        {execution.fallbacks.some(issue => issue.phase === 'setup' &&
          ['invalid_configuration', 'not_configured'].includes(issue.outcome)) && <Box>
          请管理员核对部署侧模型地址、模型名和访问凭据。
        </Box>}
        <Box>已取得的现场证据继续用于本轮判断。</Box>
      </Alert>}
      <PlanStep step={plan.primary} label={plan.primary?.mode === 'supported' ? '优先处理' : '优先核查'} evidence={evidence} onOpen={onOpen}
        onRecord={onRecordPlan && (() => onRecordPlan('primary', plan.primary))} />
      <PlanStep step={plan.follow_up} label="效果不足时" evidence={evidence} onOpen={onOpen}
        onRecord={onRecordPlan && (() => onRecordPlan('follow_up', plan.follow_up))} />
      {!plan.primary && <Box color="text-body-secondary">当前指标还不足以确定优先排查方向。</Box>}
      {plan.recovery_checks.length > 0 && <Table items={plan.recovery_checks} trackBy="probe"
        header={<Header variant="h3" description={`记录处置完成时间后，用新的 ${plan.window_seconds} 秒窗口逐项比较。`}>
          复测前核对
        </Header>} columnDefinitions={[
          {id: 'metric', header: '必验指标', cell: row => <>
            {row.evidence_id && evidence.has(row.evidence_id) ?
              <EvidenceLinks ids={[row.evidence_id]} evidence={evidence} onOpen={onOpen}/> : row.title}
            {row.per_instance && <Box color="text-body-secondary">含逐实例验收</Box>}</>},
          {id: 'baseline', header: '基线', cell: row => value(row.baseline, row.unit)},
          {id: 'condition', header: '通过条件', cell: limits},
          {id: 'samples', header: '基线样本 / 复测至少', cell: row => <>
            {value(row.baseline_samples)} / {value(recheckSampleFloor(row))}
            {row.min_traffic_ratio != null && row.per_instance && <Box color="text-body-secondary">
              各实例按自身基线计算
            </Box>}
          </>},
          {id: 'status', header: '基线状态', cell: row => <StatusIndicator type={row.baseline_state === 'ready' ? 'success' : 'warning'}>
            {baselineReadiness[row.baseline_state]}
          </StatusIndicator>},
        ]}/>}
    </SpaceBetween>
  </Container>;
}

export function DispositionPlanReference({reference, onOpen}) {
  const references = [...new Set([...reference.evidence, ...reference.context])];
  return <ExpandableSection headerText={'记录关联建议 · ' + reference.title}>
    <SpaceBetween size="xs">
      <Box>{reference.action}</Box>
      {reference.prerequisite && <Box color="text-body-secondary">当时的执行前核对 · {reference.prerequisite}</Box>}
      {references.length > 0 && <Box>原证据 · {references.map(id => `[${id}]`).join('、')}</Box>}
      {reference.recovery_checks.map(row => <Box key={row.probe}>
        {row.title} · {limits(row)} · 最少 {value(recheckSampleFloor(row))} 个样本{row.per_instance && ' · 逐实例验收'}
      </Box>)}
      {onOpen && <Button variant="inline-link" onClick={onOpen}>查看当时的调查</Button>}
    </SpaceBetween>
  </ExpandableSection>;
}

function incidentRows(detail) {
  if (detail.investigation?.evidence || detail.draft_evidence) {
    return detail.investigation?.evidence || detail.draft_evidence;
  }
  const recent = new Map();
  for (const event of detail.events || []) {
    if (event.operation === 'read_ops_signal') {
      for (const row of event.records || []) recent.set(row.id, row);
    }
  }
  return [...recent.values()];
}

export function IncidentSummary({detail, scope, onEvidence, onRecovery}) {
  const report = detail.investigation;
  const primary = detail.investigation_outdated || detail.metric_source_issue ? null : report?.operator_plan?.primary;
  const rows = incidentRows(detail);
  const keys = [...new Set([...(primary?.evidence || []), ...(report?.citations || []), ...rows.map(row => row.id)])];
  const byId = new Map(rows.map(row => [row.id, row]));
  const readings = keys.map(key => byId.get(key)).filter(row => row?.current != null).slice(0, 3);
  const started = detail.alert_started_at ?? detail.intake?.started_at;
  const draft = rows[0];
  const end = report?.anchor ?? draft?.end;
  const start = report ? end - report.window_seconds : draft?.start;
  return <Container header={<Header variant="h2" actions={<SpaceBetween direction="horizontal" size="xs">
    {onEvidence && <Button onClick={onEvidence}>查看证据</Button>}
    {onRecovery && <Button onClick={onRecovery}>处置及复测</Button>}
  </SpaceBetween>}>事件概览</Header>}>
    <SpaceBetween size="m">
      <ColumnLayout columns={3} variant="text-grid">
        <div><Box fontWeight="bold">受影响范围</Box><Box>{scope}</Box></div>
        <div><Box fontWeight="bold">{started ? '告警开始' : '调查时间'}</Box>
          <Box>{time(started ?? detail.anchor)}</Box>
          {start != null && <Box color="text-body-secondary">故障窗 {timeRange(start, end)}</Box>}</div>
        <div><Box fontWeight="bold">{primary?.mode === 'supported' ? '优先处理' : '优先核查'}</Box>
          <Box>{detail.investigation_outdated ? '需核对新到达的告警' :
            primary?.title || (report ? '证据不足，继续核查' : '等待调查证据')}</Box>
          {primary?.action && <Box color="text-body-secondary">{primary.action}</Box>}</div>
      </ColumnLayout>
      {readings.length > 0 && <ColumnLayout columns={3} variant="text-grid">
        {readings.map(row => <div key={row.id}>
          <Box fontWeight="bold">{row.title}</Box>
          <Box>{value(row.baseline, row.unit)} → {value(row.current, row.unit)}</Box>
          <Box color="text-body-secondary">{detail.investigation_outdated ? '原调查 · ' : ''}基线 → 故障窗 · [{row.id}]</Box>
        </div>)}
      </ColumnLayout>}
    </SpaceBetween>
  </Container>;
}

const handoffTime = value => new Date(value * 1000).toLocaleString('zh-CN', {hour12: false, timeZoneName: 'short'});
const handoffRange = (begin, end) => handoffTime(begin) + ' 至 ' + handoffTime(end);
const recoveryLabels = {recovered: '全部必验项达标', not_recovered: '仍异常', insufficient: '待核实'};
const readingLabels = {true: '达标', false: '超限'};

function staleRecovery(detail) {
  return detail.scope_configuration_changed || detail.verification_configuration_changed ||
    detail.verification_outdated || detail.verification_window_outdated;
}

function handoffRecovery(detail) {
  if (detail.metric_source_issue) return '指标来源已变更，需重新调查及复测';
  if (detail.verification_configuration_changed || detail.scope_configuration_changed) return '服务范围或验收规则已变更，需重新调查及复测';
  if (detail.investigation_outdated) return '收到新告警，调查最新告警窗口后再复测';
  if (detail.verification_outdated || detail.verification_window_outdated) return '告警范围已变化，需等待新窗口复测';
  if (detail.verification_progress) return '本轮已保存 ' + detail.verification_progress.samples.length + ' 条复测读数，待完成验收';
  const verdict = detail.verification?.recovery_status;
  if (recoveryLabels[verdict]) return recoveryLabels[verdict];
  if (detail.verify_available_at) return '完整窗口可用时间 ' + handoffTime(detail.verify_available_at);
  return detail.changed_at == null ? '待记录处置完成时间' : '待完成调查和复测';
}

function handoffText(detail, href, stage, rows, pending, disposition, includeNotes) {
  const report = detail.investigation;
  const primary = detail.scope_configuration_changed || detail.investigation_outdated ? null : report?.operator_plan?.primary;
  const first = rows.values().next().value;
  const link = new URL(href, window.location.origin + window.location.pathname);
  const lines = [detail.title, '服务 · ' + detail.service.id, '阶段 · ' + stage, '原事件 · ' + link.href];
  if (detail.updated != null) lines.push('事件更新 · ' + handoffTime(detail.updated));
  if (detail.alert_started_at != null) lines.push('告警开始 · ' + handoffTime(detail.alert_started_at));
  const instances = detail.alert_instance_activity || [];
  const activeInstances = instances.filter(item => item.active);
  if (activeInstances.length) {
    const abbreviated = activeInstances.length > 5 || detail.alert_instance_activity_truncated;
    lines.push('平台仍在触发 · ' + activeInstances.slice(0, 5).map(item => item.name).join('、') + (abbreviated ? ' 等' : ''));
  }
  if (detail.alert_resolved_at != null) lines.push('平台最近恢复 · ' + handoffTime(detail.alert_resolved_at));
  if (report?.anchor != null && report.window_seconds) {
    const baselineEnd = report.anchor - report.baseline_offset_seconds;
    if (Number.isFinite(baselineEnd)) lines.push('正常基线 · ' + handoffRange(baselineEnd - report.window_seconds, baselineEnd));
    lines.push('故障窗 · ' + handoffRange(report.anchor - report.window_seconds, report.anchor));
  } else if (first?.start != null && first.end != null) {
    lines.push('故障窗 · ' + handoffRange(first.start, first.end));
  }
  if (detail.metric_source_issue) {
    lines.push('调查状态 · 指标来源已变更，需按现有配置重新调查');
  } else if (detail.scope_configuration_changed) {
    lines.push('调查状态 · 服务范围已变更，需按原窗口重新调查');
  } else if (detail.investigation_outdated) {
    lines.push('调查状态 · 收到新告警，需调查最新告警窗口');
  } else {
    if (primary) {
      lines.push((primary.mode === 'supported' ? '优先处理' : '优先核查') + ' · ' + primary.title);
      if (primary.action) lines.push('建议 · ' + primary.action);
      if (primary.prerequisite) lines.push('执行前核对 · ' + primary.prerequisite);
    }
    const ids = [...new Set([...(primary?.evidence || []), ...(report?.citations || [])])];
    const evidence = ids.length ? ids.map(id => rows.get(id)) : [...rows.values()];
    for (const row of evidence.filter(row => Number.isFinite(row?.current)).slice(0, 5)) {
      lines.push('证据 · [' + row.id + '] ' + row.title + ' · 基线 ' + value(row.baseline, row.unit) +
        '，故障窗 ' + value(row.current, row.unit));
    }
    if (pending.length) lines.push('待核实 · ' + pending.slice(0, 8).join('、') + (pending.length > 8 ? '等，详见原事件' : ''));
  }
  if (detail.changed_at != null) lines.push('处置完成 · ' + handoffTime(detail.changed_at));
  if (disposition?.plan_reference) {
    const reference = disposition.plan_reference;
    lines.push('处置关联建议 · ' + reference.title);
    const checks = reference.recovery_checks.map(row => row.title);
    if (checks.length) lines.push('原建议的复测项 · ' + checks.join('、'));
  }
  if (includeNotes && disposition?.text) lines.push('现场记录 · ' + disposition.text);
  if (includeNotes && detail.shift_assignment?.note) lines.push('交接说明 · ' + detail.shift_assignment.note);
  if (includeNotes && detail.shift_assignment?.takeover?.reason) lines.push('最近接手原因 · ' + detail.shift_assignment.takeover.reason);
  lines.push('复测 · ' + handoffRecovery(detail));
  const verification = detail.verification;
  if (!staleRecovery(detail) && verification) {
    if (verification.anchor != null && verification.window_seconds) {
      lines.push('复测窗 · ' + handoffRange(verification.anchor - verification.window_seconds, verification.anchor));
    }
    for (const row of verification.evidence || []) {
      const samples = row.minimum_samples == null ? '' :
        '，样本 ' + value(row.samples) + ' / 至少 ' + value(recheckSampleFloor(row));
      const serviceStatus = Object.hasOwn(row, 'aggregate_passed') ?
        '，服务级读数' + (readingLabels[row.aggregate_passed] || '待核实') : '';
      lines.push('[' + row.id + '] ' + row.title + ' · ' + (readingLabels[row.passed] || '待核实') +
        serviceStatus + '，复测值 ' + value(row.current, row.unit) + '，通过条件 ' + limits(row) + samples);
      const unresolved = (row.instance_recovery?.items || []).filter(item => item.passed !== true);
      for (const item of unresolved.slice(0, 5)) {
        lines.push('  实例 ' + item.instance + ' · ' + (readingLabels[item.passed] || '待核实') +
          '，复测值 ' + value(item.current, row.unit) + '，通过条件 ' + limits({...item, unit: row.unit}) +
          '，样本 ' + value(item.samples) + ' / 至少 ' + value(recheckSampleFloor(item)));
      }
      if (unresolved.length > 5) lines.push('  其余 ' + (unresolved.length - 5) + ' 个实例详见原事件');
    }
  }
  return lines.join('\n');
}

export function IncidentHandoff({detail, onRecovery, eventHref, stage}) {
  const [summaryOpen, setSummaryOpen] = useState(false);
  const [includeNotes, setIncludeNotes] = useState(false);
  const staleInvestigation = detail.scope_configuration_changed || detail.investigation_outdated || detail.metric_source_issue;
  const plan = staleInvestigation ? null : detail.investigation?.operator_plan;
  const assessed = staleInvestigation ? [] : detail.investigation?.hypotheses || detail.draft_hypotheses || [];
  const rows = new Map(incidentRows(detail).map(row => [row.id, row]));
  const gaps = assessed.flatMap(item => [
    ...(item.untested_titles || []),
    ...(item.gaps || []).map(gap => (rows.get(gap.evidence)?.title || gap.probe) + '（' + (gapStatus[gap.reason] || '待补证') + '）'),
  ]);
  const notes = detail.notes || [];
  const disposition = [...notes].reverse().find(note => note.changed_at != null) || notes.at(-1);
  const evidenceSeconds = detail.first_evidence_at != null ? Math.max(0, detail.first_evidence_at - detail.created) : null;
  const pending = [...new Set(gaps)];
  const notesAvailable = Boolean(disposition?.text || detail.shift_assignment?.note || detail.shift_assignment?.takeover?.reason);
  const summary = eventHref && summaryOpen && handoffText(detail, eventHref, stage, rows, pending, disposition, includeNotes);
  return <Container header={<Header variant="h2" actions={onRecovery &&
    <Button onClick={onRecovery}>查看处置及复测</Button>}>值班交接</Header>}>
    <SpaceBetween size="m">
      <ColumnLayout columns={2} variant="text-grid">
        <div><Box fontWeight="bold">服务负责人</Box><Box>{detail.service?.owner || '待登记'}</Box></div>
        <div><Box fontWeight="bold">收到事件至首条可用证据</Box>
          <Box>{evidenceSeconds == null ? '暂无计时记录' : value(evidenceSeconds, '秒')}</Box></div>
        <div><Box fontWeight="bold">当前判断</Box>
          <Box>{detail.metric_source_issue ? '按现有指标来源重新调查' :
            detail.scope_configuration_changed ? '按现有服务范围重新调查' :
            detail.investigation_outdated ? '调查最新告警窗口' :
            plan?.primary ? (plan.primary.mode === 'supported' ? '优先处理 · ' : '待核实 · ') + plan.primary.title :
            assessed.filter(item => item.support?.length).map(item => item.title).join('、') || '等待判断'}</Box></div>
        <div><Box fontWeight="bold">待核实项</Box>
          <Box>{pending.join('、') || (assessed.length ? '当前暂无缺项' : '等待取证')}</Box></div>
        <div><Box fontWeight="bold">人工处置</Box><Box>{disposition?.text || '尚未记录'}</Box>
          {disposition?.plan_reference && <Box color="text-body-secondary">关联建议 · {disposition.plan_reference.title}</Box>}
          {detail.changed_at != null && <Box color="text-body-secondary">完成于 {time(detail.changed_at)}</Box>}</div>
        <div><Box fontWeight="bold">复测条件</Box><Box>{handoffRecovery(detail)}</Box>
          {(plan?.recovery_checks || []).map(row => <Box key={row.probe} color="text-body-secondary">
            {row.title} · {limits(row)} · 最少 {value(recheckSampleFloor(row))} 个样本
          </Box>)}</div>
      </ColumnLayout>
      {eventHref && <ExpandableSection headerText="工单摘要" expanded={summaryOpen}
        onChange={({detail}) => setSummaryOpen(detail.expanded)}>
        {summary && <SpaceBetween size="s">
          {notesAvailable && <Toggle checked={includeNotes} onChange={({detail}) => setIncludeNotes(detail.checked)}>
            附上现场记录和交接说明
          </Toggle>}
          <Textarea ariaLabel="工单摘要预览" value={summary} readOnly rows={9}/>
          <CopyToClipboard textToCopy={summary} copyButtonText="复制工单摘要"
            copySuccessText="已复制工单摘要" copyErrorText="复制失败，请在预览中手动选择"/>
        </SpaceBetween>}
      </ExpandableSection>}
    </SpaceBetween>
  </Container>;
}

export function IncidentEvidence({detail, dashboard, onRetry, retryBusy, onRecovery, onRecordPlan, intakeHref}) {
  const investigation = detail.investigation;
  const evidence = incidentRows(detail);
  const byId = new Map(evidence.map(row => [row.id, row]));
  const reportKey = [detail.id, investigation?.id, detail.anchor, detail.archived].join(':');
  const [selected, setSelected] = useState(null);
  const inspect = row => setSelected({reportKey, row});
  const cited = new Set(investigation?.citations || []);
  const assessed = (investigation?.hypotheses || detail.draft_hypotheses || []).filter(item => assessmentStatus[item.status]);
  const retryableIds = new Set(detail.retryable_evidence || []);
  const retry = detail.last_retry;
  const retryReads = describeReads(retry?.status);
  const retryInstances = describeReads(retry?.instance_status);
  const retrySamples = describeReads(retry?.instance_sample_status);
  return <SpaceBetween size="l">
    <Windows detail={detail} dashboard={dashboard} record={evidence[0]} />
    {detail.investigation_outdated && investigation && <Alert type="warning">
      下方报告及处置建议对应原故障窗。新到达告警的影响需要在新窗口核实。
    </Alert>}
    {investigation?.continued_from && <Box color="text-body-secondary">
      已沿用原调查证据 · 本轮新增 {investigation.new_queries} 项查询
    </Box>}
    <Assessments items={assessed} evidence={byId} onOpen={inspect} />
    <OperatorPlan plan={investigation?.operator_plan} execution={investigation?.model_execution}
      evidence={byId} onOpen={inspect} onRecovery={onRecovery} onRecordPlan={onRecordPlan} />
    <Table items={evidence} trackBy="id" header={<Header variant="h2" counter={'(' + evidence.length + ')'}>调查证据</Header>}
      columnDefinitions={[
        {id: 'metric', header: '指标', cell: row => <>
          <Button variant="inline-link" onClick={() => inspect(row)}>{row.title}</Button>
          <Box color="text-body-secondary">{row.id}</Box></>},
        {id: 'baseline', header: '基线', cell: row => value(row.baseline, row.unit)},
        {id: 'current', header: '故障窗', cell: row => value(row.current, row.unit)},
        {id: 'state', header: '证据状态', cell: row => {
          const flags = Object.values(row.read_status || {});
          if (flags.includes('denied')) return <StatusIndicator type="warning">权限不足</StatusIndicator>;
          if (flags.includes('timeout')) return <StatusIndicator type="warning">查询超时</StatusIndicator>;
          if (flags.includes('failed')) return <StatusIndicator type="warning">读取失败</StatusIndicator>;
          if (flags.includes('not_configured')) return <StatusIndicator type="warning">目标配置待检查</StatusIndicator>;
          if (flags.includes('empty') || row.current == null) return <StatusIndicator type="pending">待核实</StatusIndicator>;
          if (needsInstanceRead(row)) return <StatusIndicator type="warning">实例明细待核实</StatusIndicator>;
          if (row.diagnostic_context) return <StatusIndicator type="info">同期样本</StatusIndicator>;
          return cited.has(row.id) ? <StatusIndicator type="warning">异常 · 已引用</StatusIndicator> :
            <StatusIndicator type="info">已取证</StatusIndicator>;
        }},
        {id: 'query', header: '来源', cell: row => <SpaceBetween size="xs">
          <QueryDetail row={row} job={detail.job} dashboard={dashboard} intakeHref={intakeHref} />
          {onRetry && retryableIds.has(row.id) &&
            <Button variant="inline-link" disabled={retryBusy} onClick={() => onRetry(row.id)}>重试此项</Button>}
        </SpaceBetween>},
      ]} empty={<Box textAlign="center" padding="m">调查取证后会显示基线、故障值和查询来源。</Box>} />
    {(retryReads || retryInstances || retrySamples) && <Box color="text-body-secondary">
      最近重试 [{retry.evidence_id}]{retryReads && ' · ' + retryReads}{retryInstances && ' · 实例 ' + retryInstances}
      {retrySamples && ' · 实例样本 ' + retrySamples}
    </Box>}
    {evidence.filter(row => row.instances?.length).map(row => <InvestigationInstances key={row.id} evidence={row}/>)}
    {!investigation?.operator_plan && investigation?.recommendations?.length > 0 &&
      <Container header={<Header variant="h2">建议与待核实项</Header>}>
      <SpaceBetween size="m">
        <ol className="evidence-list">{investigation.recommendations.map((item, index) => <li key={index}>{item}</li>)}</ol>
        {investigation.unverified?.length > 0 && <ExpandableSection headerText="待核实项">
          <ul className="evidence-list">{investigation.unverified.map((item, index) => <li key={index}>{item}</li>)}</ul>
        </ExpandableSection>}
      </SpaceBetween>
    </Container>}
    {selected?.reportKey === reportKey && <EvidenceReadingModal row={selected.row} detail={detail} dashboard={dashboard}
      intakeHref={intakeHref} onDismiss={() => setSelected(null)} />}
  </SpaceBetween>;
}

function InvestigationInstances({evidence}) {
  return <Table trackBy="instance" header={<Header variant="h2">{evidence.title} · 实例明细</Header>}
    items={evidence.instances} columnDefinitions={[
      {id: 'instance', header: '实例', cell: row => row.instance},
      {id: 'before', header: '基线', cell: row => value(row.baseline, evidence.unit)},
      {id: 'incident', header: '故障窗', cell: row => value(row.current, evidence.unit)},
    ]} />;
}

const verdict = {
  recovered: ['success', '复测达标'],
  not_recovered: ['error', '未达标 · 事件仍需处理'],
  insufficient: ['warning', '数据不足 · 恢复待核实'],
};

function Readout({passed}) {
  return <StatusIndicator type={passed === false ? 'error' : passed === true ? 'success' : 'warning'}>
    {passed === false ? '超限' : passed === true ? '达标' : '待核实'}
  </StatusIndicator>;
}

function limits(row) {
  const bounds = [];
  if (row.lower != null) bounds.push('≥ ' + value(row.lower, row.unit));
  if (row.upper != null) bounds.push('≤ ' + value(row.upper, row.unit));
  return bounds.join('，') || '缺少阈值';
}

function RecoveryReading({reading, unit, samples, showSamples, minimum, failed}) {
  return <SpaceBetween size="xxs">
    <span className={failed ? 'over-limit' : undefined}>{value(reading, unit)}</span>
    {showSamples && <Box color="text-body-secondary">
      {samples == null ? '样本量待核实' : '样本量 ' + value(samples)}{minimum != null && ' / 至少 ' + value(minimum)}
    </Box>}
  </SpaceBetween>;
}

function EvidenceReadingModal({row, detail, dashboard, intakeHref, onDismiss, verification = false}) {
  const prior = detail.investigation?.id && detail.investigation.id === detail.verification?.recovery_of ?
    detail.investigation : null;
  const measurements = [
    {label: '基线', reading: row.baseline, samples: row.baseline_samples, minimum: row.minimum_samples,
      start: row.baseline_start, end: row.baseline_end},
    {label: '故障窗', reading: verification ? row.incident : row.current, samples: row.incident_samples,
      start: verification ? (prior ? prior.anchor - prior.window_seconds : null) : row.start,
      end: verification ? prior?.anchor : row.end},
    ...(verification ? [{label: '复测窗', reading: row.current, samples: row.samples, minimum: recheckSampleFloor(row),
      start: row.start, end: row.end}] : []),
  ];
  return <Modal visible size="large" header={row.title + ' [' + row.id + ']'} onDismiss={onDismiss}
    closeAriaLabel="关闭证据详情" footer={<Box float="right"><Button onClick={onDismiss}>关闭</Button></Box>}>
    <SpaceBetween size="m">
      {detail.investigation_outdated || detail.metric_source_issue || detail.scope_configuration_changed ||
        (verification && staleRecovery(detail)) ? <Alert type="warning">此读数来自此前保存的窗口，请按当前范围核对。</Alert> : null}
      <ColumnLayout columns={verification ? 3 : 2} variant="text-grid">
        {measurements.map(item => <div key={item.label}><Box fontWeight="bold">{item.label}</Box>
          <RecoveryReading reading={item.reading} unit={row.unit} samples={item.samples} minimum={item.minimum}
            showSamples={verification && row.minimum_samples != null}/>
          {item.start != null && item.end != null && <Box color="text-body-secondary">{timeRange(item.start, item.end)}</Box>}
        </div>)}
      </ColumnLayout>
      {verification && <div><Readout passed={row.passed}/> · 通过条件 {limits(row)}</div>}
      <QueryDetail row={row} job={detail.job} dashboard={dashboard} intakeHref={intakeHref} verification={verification} expanded/>
      {verification && row.instance_recovery && <RecoveryInstances check={row}/>}
      {!verification && row.instances?.length > 0 && <InvestigationInstances evidence={row}/>}
    </SpaceBetween>
  </Modal>;
}

export function IncidentRecovery({detail, dashboard, intakeHref, onAdjustWindow, closeAction, onRetryVerification, retryBusy}) {
  const report = detail.verification;
  const reportKey = [detail.id, report?.id, report?.anchor, detail.archived].join(':');
  const [selected, setSelected] = useState(null);
  const inspect = row => setSelected({reportKey, row});
  const progress = detail.verification_progress;
  const stale = staleRecovery(detail);
  const outcome = stale ? null : verdict[report?.recovery_status];
  const followup = !stale && detail.verification_followup;
  const rows = report?.evidence || [];
  const failures = rows.filter(row => row.passed === false);
  const pending = rows.filter(row => row.passed == null);
  const aggregateStatus = row => Object.hasOwn(row, 'aggregate_passed') ? row.aggregate_passed : row.passed;
  const explainFailure = row => {
    if (aggregateStatus(row) === false) return value(row.current, row.unit) + '，要求 ' + limits(row);
    return row.instance_recovery?.items.filter(item => item.passed === false)
      .map(item => item.instance + ' ' + value(item.current, row.unit) + '，要求 ' + limits(item)).join('；') || '未满足验收条件';
  };
  return <SpaceBetween size="l">
    <Windows detail={detail} dashboard={dashboard} />
    {!detail.investigation_outdated && (detail.verification_outdated || detail.verification_window_outdated) && <Alert type="warning" header="新告警改变了验收窗口">
      已获取的读数仍可查看。{detail.verify_available_at &&
        '可在 ' + time(detail.verify_available_at) + ' 后用完整新窗口复测。'}
    </Alert>}
    {progress && <Container header={<Header variant="h2" counter={`(${progress.samples.length}/${progress.total})`}>
      复测取证
    </Header>}>
      <SpaceBetween size="s">
        <Box>{detail.archived ? '这是该轮停止前保存的读数，供交接和复核。' :
          detail.investigation_outdated ? '这批读数对应原范围。调查最新告警窗口后再复测。' :
          detail.verification_window_outdated ? '本轮窗口已失效，新一轮需要重新取数。' :
          detail.state === 'pausing' ? '当前查询返回后暂停。' :
          ['paused', 'human', 'failed'].includes(detail.state) ? '点击「继续复测」沿用本轮窗口和已保存读数。' :
            '读数会逐项保存，取证结束后按必验条件计算结果。'}</Box>
        {progress.samples.map(row => <div key={row.id}>
          <Box>{row.title} · {value(row.current, row.unit)}{row.current == null ? ' · 读取结果待核实' : ''}</Box>
          <QueryDetail row={row} job={detail.job} dashboard={dashboard} intakeHref={intakeHref} verification />
        </div>)}
      </SpaceBetween>
    </Container>}
    {outcome && <Alert type={outcome[0]} header={outcome[1]} action={closeAction || undefined}>
      <SpaceBetween size="xs">
        {failures.map(row => <Box key={row.id}>
          <Button variant="inline-link" onClick={() => inspect(row)}>{row.title}</Button> · {explainFailure(row)}
        </Box>)}
        {pending.length > 0 && <Box>待核实 · {pending.map((row, index) => <React.Fragment key={row.id}>
          {index > 0 && '、'}
          <Button variant="inline-link" onClick={() => inspect(row)}>{row.title}</Button>
          {row.instance_recovery && row.instance_recovery.passed == null && '（实例证据不足）'}
        </React.Fragment>)}</Box>}
        {!failures.length && !pending.length && rows.length > 0 &&
          <Box>{detail.service ? '所有必验指标及样本量达到各自标准。' : '已观测的异常指标回到容差。'}</Box>}
        {detail.can_retry_verification && <Box>点指标旁的「补采此项」可沿用原窗口补读。共用的样本量会同步更新。</Box>}
      </SpaceBetween>
    </Alert>}
    {followup && (followup.history.length > 0 || followup.shortfalls.length > 0 || followup.thresholds.length > 0) &&
      <Container header={<Header variant="h2">待补核对</Header>}>
        <SpaceBetween size="m">
          {followup.history.length > 0 && <div>
            <Box fontWeight="bold">原调查证据不足</Box>
            <Box>{followup.history.join('、')}。先在「证据与建议」检查原读数。需要更换基线时，重新选择调查窗口。</Box>
            {onAdjustWindow && <Button variant="inline-link" onClick={onAdjustWindow}>调整调查窗口</Button>}
          </div>}
          {followup.shortfalls.length > 0 && <div>
            <Box fontWeight="bold">复测窗样本不足</Box>
            {followup.shortfalls.map(sample => <Box key={sample.title}>
              {sample.title} · 实际 {value(sample.samples)} / 至少 {value(sample.minimum)}
            </Box>)}
            {followup.fresh_window_at && <Box>
              下一完整窗口在 {time(followup.fresh_window_at)} 后可读。随后可在上方点「用下一完整窗口复测」。
            </Box>}
          </div>}
          {followup.thresholds.length > 0 && <div>
            <Box fontWeight="bold">缺验收阈值</Box>
            <Box>{followup.thresholds.join('、')}。请核对服务的复测规则，再用当前配置调查。</Box>
          </div>}
        </SpaceBetween>
      </Container>}
    {(!progress || rows.length > 0) && <Table items={rows} trackBy="id" header={<Header variant="h2"
      description={stale && rows.length ? '以下是原复测窗口的记录，当前验收待核实。' : undefined}>
      {stale && rows.length ? '原复测记录' : '逐项复测'}</Header>} columnDefinitions={[
      {id: 'name', header: '必验指标', cell: row => <Button variant="inline-link" onClick={() => inspect(row)}>
        {row.passed === false ? <span className="over-limit">{row.title}</span> : row.title}
      </Button>},
      {id: 'baseline', header: '基线', cell: row => <RecoveryReading reading={row.baseline} unit={row.unit}
        samples={row.baseline_samples} showSamples={row.minimum_samples != null} minimum={row.minimum_samples}/>},
      {id: 'incident', header: '故障窗', cell: row => <RecoveryReading reading={row.incident} unit={row.unit}
        samples={row.incident_samples} showSamples={row.minimum_samples != null}/>},
      {id: 'current', header: '复测窗', cell: row => <RecoveryReading reading={row.current} unit={row.unit}
        samples={row.samples} showSamples={row.minimum_samples != null} minimum={recheckSampleFloor(row)}
        failed={aggregateStatus(row) === false}/>},
      {id: 'limits', header: '通过条件', cell: row => limits(row)},
      {id: 'status', header: '结果', cell: row => <SpaceBetween size="xxs">
        <Readout passed={row.passed} />
        {row.instance_recovery && <Box color="text-body-secondary">服务指标 <Readout passed={aggregateStatus(row)} /></Box>}
        {aggregateStatus(row) == null && row.quality && <Box color="text-body-secondary">{row.quality}</Box>}
        {onRetryVerification && detail.verification_retry_probes?.includes(row.probe) &&
          <Button variant="inline-link" disabled={retryBusy} ariaLabel={'补采 ' + row.title}
            onClick={() => onRetryVerification(row.probe)}>补采此项</Button>}
        <QueryDetail row={row} job={detail.job} dashboard={dashboard} intakeHref={intakeHref} verification />
      </SpaceBetween>},
    ]} empty={<Box textAlign="center" padding="m">记录处置后发起复测，这里会列出每项结果。</Box>} />}
    {rows.filter(row => row.instance_recovery).map(check => <RecoveryInstances key={check.probe} check={check}/>)}
    {selected?.reportKey === reportKey && <EvidenceReadingModal row={selected.row} detail={detail} dashboard={dashboard}
      intakeHref={intakeHref} onDismiss={() => setSelected(null)} verification />}
  </SpaceBetween>;
}

function RecoveryInstances({check}) {
  return <Table items={check.instance_recovery.items}
      trackBy="instance" header={<Header variant="h2" description={check.instance_recovery.complete ? undefined :
        '部分窗口的实例覆盖不全，表中仍保留已确认的超限结果。'}>{check.title} · 逐实例复测</Header>}
      columnDefinitions={[
        {id: 'instance', header: '实例', cell: row => row.instance},
        {id: 'baseline', header: '基线', cell: row => value(row.baseline, check.unit)},
        {id: 'incident', header: '故障窗', cell: row => value(row.incident, check.unit)},
        {id: 'current', header: '复测窗', cell: row => value(row.current, check.unit)},
        {id: 'limit', header: '通过条件', cell: limits},
        {id: 'samples', header: '基线 / 故障 / 复测样本', cell: row =>
          `${value(row.baseline_samples)} / ${value(row.incident_samples)} / ${value(row.samples)}（复测至少 ${value(recheckSampleFloor(row))}）`},
        {id: 'status', header: '结果', cell: row => <SpaceBetween size="xxs"><Readout passed={row.passed}/>
          {row.passed == null && <Box color="text-body-secondary">{row.quality}</Box>}</SpaceBetween>},
      ]} empty={<Box textAlign="center">三个窗口尚无可比较的实例读数。</Box>} />;
}
