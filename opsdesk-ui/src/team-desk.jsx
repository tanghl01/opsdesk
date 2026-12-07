import React, {useEffect, useRef, useState} from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Container from '@cloudscape-design/components/container';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import FormField from '@cloudscape-design/components/form-field';
import Header from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import Link from '@cloudscape-design/components/link';
import Modal from '@cloudscape-design/components/modal';
import SegmentedControl from '@cloudscape-design/components/segmented-control';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Table from '@cloudscape-design/components/table';
import Tabs from '@cloudscape-design/components/tabs';
import Textarea from '@cloudscape-design/components/textarea';
import {DispositionPlanReference, IncidentEvidence, IncidentHandoff, IncidentRecovery, IncidentSummary,
  investigationIssueLabels} from './event-evidence';
import {ExperienceMatches, ExperienceReview} from './team-experience';
import TrialFeedback from './team-trial';
import {reasonCounts, routeReason} from './team-alert-labels';
import TeamReplayExport from './team-replay-export';
import {LiveInvestigationStatus, Timeline} from './events';
import {RunbookResults} from './settings';
import {isTemporaryConnectionError} from './http';

const base = '/api/team';
const recoveryActions = ['verify', 'retry_verification', 'close'];

function newSubmissionId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
}

function submissionId(pending, content) {
  const signature = JSON.stringify(content);
  if (pending.current?.signature !== signature) {
    pending.current = {signature, id: newSubmissionId()};
  }
  return pending.current.id;
}

const emptyQueue = {items: [], total: 0, next: null};
const queueModes = [
  {id: 'open', text: '未关单'}, {id: 'mine', text: '我跟进的'},
  {id: 'handoff', text: '待接班'}, {id: 'closed', text: '已关单'},
];
const emptyQueueText = {
  open: '没有未关单事件。', mine: '没有由我跟进的未关单事件。',
  handoff: '没有待接班事件。', closed: '没有已关单事件。', unassigned: '没有待归属告警。',
};
const descriptions = {
  queued: ['pending', '等待取证'], running: ['in-progress', '正在调查'], pausing: ['pending', '等待暂停'],
  paused: ['stopped', '已暂停'], human: ['info', '人工接管'], pending: ['pending', '待处理'],
  verify_queued: ['pending', '等待复测'], verifying: ['in-progress', '正在复测'],
  retry_queued: ['pending', '等待单项重试'], retrying: ['in-progress', '正在重试单项'],
  complete: ['success', '调查完成'], failed: ['error', '调查中断'], closed: ['stopped', '已关闭'],
  recovered: ['success', '复测达标'], not_recovered: ['error', '仍异常'], insufficient: ['warning', '恢复待核实'],
};
const timeText = value => value ? new Date(value * 1000).toLocaleString('zh-CN', {hour12: false}) : '—';
const source = name => ({grafana: 'Grafana', alertmanager: 'Alertmanager', aws: 'AWS CloudWatch', zabbix: 'Zabbix'}[name] || name);
const binding = item => item.service ? item.service.name + ' · ' + item.service.environment :
  routeReason(item.binding_status) + ' · 待归属';
const finished = ['complete', 'failed', 'human', 'paused'];
const restartable = ['pending', 'paused', 'human', 'failed'];
const pausable = ['queued', 'running', 'verify_queued', 'verifying', 'retry_queued', 'retrying'];
const issueGuidance = {
  session_expired: '重新登录，或由另一位有该服务操作权限的值班员打开这个事件继续。',
  operator_denied: '由有该服务操作权限的值班员接手。需要调整授权时，联系服务管理员。',
  alert_route_changed: '到「监控接入」核对告警路由。确认事件归属后，可由值班员发起人工调查。',
  alert_window_changed: '已保存读数。请调查最新告警窗口，待处置后的完整窗口可读后再复测。',
  scope_changed: '请按现有配置在原窗口重新调查。旧证据可在调查历史中核对。',
  source_changed: '核对地址、租户和标签。确认采用新数据源时，按原窗口重新调查。',
  source_unavailable: '检查当前服务的监控接入。恢复数据源后，在原事件继续取证。',
  catalog_unavailable: '请让工作台管理员核对目录文件或登记库，恢复后从原事件继续。',
  worker_requeued: '有空闲处理槽位时，后台会从已保存的位置继续。',
  worker_paused: '重新开始前，值班员可以先查看已保存的证据。',
  worker_exhausted: '先在「实时监控」查看工作台运行状态，确认后台工作进程正常后再继续。',
  workflow_failed: '查看当前步骤和已保存的读数，再决定继续取证还是重试该项。',
};
const localDateTime = value => {
  const date = new Date(value * 1000);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 19);
};

function EventStatus({event}) {
  const [type, text] = !event.service && event.state === 'pending' ? ['warning', '待归属'] :
    descriptions[event.state === 'complete' && event.recovery_status || event.state] || descriptions.pending;
  return <StatusIndicator type={type}>{text}</StatusIndicator>;
}

function WindowEditor({event, onDismiss, onAction, busy, error}) {
  const [at, setAt] = useState(localDateTime(event.anchor));
  const [window, setWindow] = useState(event.window);
  const [offset, setOffset] = useState(event.baseline_offset || '');
  const date = new Date(at);
  const valid = at && Number.isFinite(+date) && +date <= Date.now() && window.trim();
  return <Modal visible onDismiss={onDismiss} header="调整调查窗口"
    footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
      <Button onClick={onDismiss} disabled={busy}>取消</Button>
      <Button variant="primary" loading={busy} disabled={!valid} onClick={async () => {
        if (await onAction({action: 'rescope', at: date.toISOString(), window: window.trim(),
          baseline_offset: offset.trim() || null})) onDismiss();
      }}>用新窗口调查</Button>
    </SpaceBetween></Box>}>
    <SpaceBetween size="m">
      {error && <Alert type="error">{error}</Alert>}
      <Alert type="info">使用新窗口重新取证，原报告、复测和查询记录可在「调查历史」查看。</Alert>
      <FormField label="故障窗结束时间" errorText={at && !valid && window.trim() ? '选择当前时间或历史时间。' : undefined}>
        <input type="datetime-local" aria-label="故障窗结束时间" step="1" className="date-field"
          value={at} onChange={event => setAt(event.target.value)}/>
      </FormField>
      <ColumnLayout columns={2}>
        <FormField label="窗长" description="例如 5m、45s 或 1h。">
          <Input value={window} onChange={({detail}) => setWindow(detail.value)}/>
        </FormField>
        <FormField label="基线偏移" description="留空使用紧邻故障窗的上一等长窗口。">
          <Input value={offset} onChange={({detail}) => setOffset(detail.value)}/>
        </FormField>
      </ColumnLayout>
    </SpaceBetween>
  </Modal>;
}

function ModelUsage({calls}) {
  const format = (field, digits = 0) => {
    const reported = calls.filter(call => call[field] != null);
    if (!reported.length) return '未取得';
    const total = reported.reduce((sum, call) => sum + call[field], 0);
    const amount = total.toLocaleString('zh-CN', {maximumFractionDigits: digits});
    const partial = reported.length === calls.length ? '' : '（' + (calls.length - reported.length) + ' 次缺数据）';
    return amount + partial;
  };
  const unconfirmed = calls.filter(call => call.outcome === 'started').length;
  return <Container header={<Header variant="h2">模型用量</Header>}>
    <ColumnLayout columns={4} variant="text-grid">
      <div><Box fontWeight="bold">调用次数</Box><Box>{calls.length}{unconfirmed ? '（' + unconfirmed + ' 次未确认）' : ''}</Box></div>
      <div><Box fontWeight="bold">输入 / 输出 Token</Box><Box>{format('input_tokens')} / {format('output_tokens')}</Box></div>
      <div><Box fontWeight="bold">累计耗时（秒）</Box><Box>{format('seconds', 2)}</Box></div>
      <div><Box fontWeight="bold">估算费用（USD）</Box><Box>{format('estimated_usd', 8)}</Box></div>
    </ColumnLayout>
  </Container>;
}

function AssignmentReview({event, onAssign, busy}) {
  const [targetId, setTargetId] = useState('');
  const [reason, setReason] = useState('');
  const review = event.assignment_review;
  const options = review.targets.map(item => ({
    value: item.id, label: item.name + ' · ' + item.environment,
    description: item.id,
  }));
  const target = options.find(item => item.value === targetId) || null;
  const labels = Object.entries(review.scope_labels);
  const match = review.rule_match;
  return <Container header={<Header variant="h2">确认告警归属</Header>}>
    <SpaceBetween size="m">
      <Box>{routeReason(review.routing_status || event.binding_status)}</Box>
      {labels.length ? <Box>告警范围 · {labels.map(([key, value]) => key + '=' + (value ?? '无效')).join(' · ')}</Box> :
        <Box color="text-body-secondary">告警缺少范围标签，请根据监控平台和现场记录核对服务与环境。</Box>}
      {match && <Alert type="info" header="当前规则已唯一匹配"
        action={<Button variant="primary" loading={busy}
          onClick={() => onAssign({service: match.service.id, route_revision: match.revision})}>
          {event.alert_status === 'firing' ? '按规则归属并开始调查' : '按规则归属'}
        </Button>}>
        {match.service.name} · {match.service.id}
      </Alert>}
      {review.routing_status === 'saved_labels_incomplete' && <Box color="text-body-secondary">
        规则新增标签时，可让平台重发同一条正式通知，再返回本事件核对。也可以依据现场记录人工确认。
      </Box>}
      {!options.length ? <Alert type="warning">
        当前没有可确认的服务。请核对告警标签、接收器登记的目标和此服务的事件操作权限。
      </Alert> : <>
        <FormField label="归属服务">
          <Select options={options} selectedOption={target} disabled={busy} placeholder="选择已核对的服务与环境"
            onChange={({detail}) => setTargetId(detail.selectedOption.value)}/>
        </FormField>
        <FormField label="归属依据" description="记录用于确认服务范围的现场信息。" errorText={reason.length > 500 ? '最多 500 字' : undefined}>
          <Textarea value={reason} disabled={busy} onChange={({detail}) => setReason(detail.value)} />
        </FormField>
        <Button variant={match ? 'normal' : 'primary'} loading={busy} disabled={!target || !reason.trim() || reason.length > 500}
          onClick={() => onAssign({service: targetId, reason})}>
          {event.alert_status === 'firing' ? '确认归属并开始调查' : '确认归属'}
        </Button>
      </>}
    </SpaceBetween>
  </Container>;
}

function LiveTeamTimeline({event, teamRequest}) {
  const seen = useRef(event.events.at(-1)?.seq || 0);
  const activity = useRef(null);
  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    const path = base + '/events/' + event.id;
    const current = {watch: null, flush};
    activity.current = current;

    async function flush() {
      const watch = current.watch;
      if (!watch?.registered || watch.sending || !watch.painted.size || document.visibilityState !== 'visible') return;
      watch.sending = true;
      try {
        while (current.watch === watch && watch.painted.size) {
          const sequences = [...watch.painted].slice(0, 128);
          await teamRequest(path + '/rendered', {signal, body: {watch_id: watch.id, sequences}});
          sequences.forEach(seq => watch.painted.delete(seq));
        }
      } catch {
        // Keep these rows queued for the next heartbeat. The receipt endpoint is idempotent.
      } finally {watch.sending = false;}
    }

    async function pulse() {
      const watch = current.watch;
      if (!watch || watch.pulsing || document.visibilityState !== 'visible') return;
      watch.pulsing = true;
      try {
        await teamRequest(path + '/progress-watch', {signal, body: {watch_id: watch.id, visible: true}});
        watch.registered = true;
      } catch {
        // A later heartbeat can renew the foreground view after a transient failure.
      } finally {watch.pulsing = false;}
      if (current.watch === watch) flush();
    }

    function close() {
      const watch = current.watch;
      current.watch = null;
      if (watch) teamRequest(path + '/progress-watch', {keepalive: true, body: {watch_id: watch.id, visible: false}}).catch(() => {});
    }
    function syncVisibility() {
      if (document.visibilityState !== 'visible') close();
      else if (!current.watch) {
        current.watch = {id: crypto.randomUUID().replaceAll('-', ''), painted: new Set()};
        pulse();
      }
    }
    document.addEventListener('visibilitychange', syncVisibility);
    window.addEventListener('pagehide', close);
    window.addEventListener('pageshow', syncVisibility);
    syncVisibility();
    const timer = setInterval(pulse, 2000);
    return () => {
      close();
      controller.abort();
      clearInterval(timer);
      document.removeEventListener('visibilitychange', syncVisibility);
      window.removeEventListener('pagehide', close);
      window.removeEventListener('pageshow', syncVisibility);
    };
  }, [event.id, teamRequest]);

  useEffect(() => {
    const previous = seen.current;
    seen.current = Math.max(previous, event.events.at(-1)?.seq || 0);
    const current = activity.current;
    const watch = current?.watch;
    if (!watch || previous === seen.current || document.visibilityState !== 'visible') return;
    const sequences = event.events.filter(row => row.written_at && row.seq > previous).map(row => row.seq);
    if (!sequences.length) return;
    // The second frame runs after the updated timeline has had a frame to paint.
    requestAnimationFrame(() => requestAnimationFrame(() => {
      if (current.watch !== watch || document.visibilityState !== 'visible') return;
      sequences.forEach(seq => watch.painted.add(seq));
      current.flush();
    }));
  }, [event.id, event.events, teamRequest]);
  return <Timeline events={event.events}/>;
}

const handoffChanges = {
  alert: '告警情况有更新', investigation: '调查时间窗或报告有更新', disposition: '处置完成时间有更新',
  verification: '复测窗口或结果有更新', state: '执行阶段有更新',
};

function ShiftAssignment({event, active, onAction, onProgress, onRecovery, busy, error}) {
  const shift = event.shift_assignment;
  const [draft, setDraft] = useState(null);
  if (!shift) return null;
  const awaiting = event.awaiting_handoff;
  const status = shift.owner ? shift.owner + (shift.is_mine ? '（我）' : '') :
    event.state === 'closed' ? '关单时无人认领' : '待认领';
  const changed = draft && draft.revision !== shift.revision;
  const taking = draft?.action === 'take_incident';
  const takeover = shift.takeover;
  const changes = (shift.changes_since_offer || []).map(change => handoffChanges[change]).filter(Boolean);
  async function submit() {
    if (await onAction({action: draft.action, note: draft.note, shift_revision: draft.revision})) setDraft(null);
  }
  let controls;
  if (active && (awaiting || !shift.owner)) {
    controls = <Button variant={awaiting && shift.is_mine ? 'normal' : 'primary'}
      loading={busy} onClick={() => onAction({
        action: awaiting ? 'accept_handoff' : 'claim_incident', shift_revision: shift.revision,
      })}>{awaiting ? (shift.is_mine ? '收回交接' : '接受交接') : '认领事件'}</Button>;
  } else if (active) {
    controls = <Button loading={busy} onClick={() => setDraft({
      action: shift.is_mine ? 'offer_handoff' : 'take_incident', note: '', revision: shift.revision,
    })}>{shift.is_mine ? '发起交接' : '直接接手'}</Button>;
  }
  return <Container header={<Header variant="h2" actions={controls}>
    事件跟进</Header>}>
    <SpaceBetween size="m">
      <ColumnLayout columns={2} variant="text-grid">
        <div><Box fontWeight="bold">{event.state === 'closed' ? '关单时跟进人' : '当前跟进人'}</Box><Box>{status}</Box>
          {awaiting && <StatusIndicator type="pending">待接班</StatusIndicator>}</div>
        {shift.claimed_at && <div><Box fontWeight="bold">开始跟进</Box><Box>{timeText(shift.claimed_at)}</Box></div>}
      </ColumnLayout>
      {shift.offered_at && <div>
        <Box fontWeight="bold">{awaiting ? '待接班事项' :
          shift.offer_status === 'withdrawn' ? '已收回的交接说明' : '最近一次交接说明'}</Box>
        <Box color="text-body-secondary">{shift.offered_by} · {timeText(shift.offered_at)}</Box>
        <div style={{whiteSpace: 'pre-wrap', overflowWrap: 'anywhere'}}>{shift.note}</div>
      </div>}
      {changes.length > 0 && <Alert type="info" header="发起交接后有更新"
        action={<SpaceBetween direction="horizontal" size="xs">
          <Button onClick={onProgress}>查看调查进度</Button>
          <Button onClick={onRecovery}>查看处置及复测</Button>
        </SpaceBetween>}>
        {changes.join('、')}。发起时处于「{descriptions[shift.offered_state]?.[1] || '待处理'}」。
      </Alert>}
      {takeover && <div>
        <Box fontWeight="bold">最近一次直接接手</Box>
        <Box color="text-body-secondary">{takeover.previous_owner} → {takeover.owner} · {timeText(takeover.at)}</Box>
        <div style={{whiteSpace: 'pre-wrap', overflowWrap: 'anywhere'}}>{takeover.reason}</div>
      </div>}
    </SpaceBetween>
    {draft && <Modal visible header={taking ? '直接接手事件' : '发起交接'} onDismiss={() => {if (!busy) setDraft(null);}}
      closeAriaLabel="关闭交接表单"
      footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
        <Button disabled={busy} onClick={() => setDraft(null)}>取消</Button>
        <Button variant="primary" loading={busy} disabled={!active || changed || !draft.note.trim()} onClick={submit}>
          {taking ? '确认接手' : '提交交接'}</Button>
      </SpaceBetween></Box>}>
      <SpaceBetween size="m">
        {changed ? <Alert type="warning">交接记录已变化。请关闭表单后查看当前跟进人。</Alert> :
          error && <Alert type="error">{error}</Alert>}
        {taking && <Box>当前由 {shift.owner} 跟进。确认后由你负责跟进，正在执行的调查或复测会继续。</Box>}
        <FormField label={taking ? '接手原因' : '接班人需要继续处理的事项'}
          description={taking ? '例如，原跟进人已下线，当前告警需要继续处理。' : '填写待核实项、外部变更进度或下次复测时间。'}>
          <Textarea rows={4} value={draft.note} disabled={busy}
            onChange={({detail}) => setDraft({...draft, note: detail.value.slice(0, 500)})}/>
        </FormField>
      </SpaceBetween>
    </Modal>}
  </Container>;
}

const auditActions = {
  alert_firing: '接收触发告警', alert_assigned: '人工确认告警归属', alert_rule_assigned: '按当前规则确认告警归属',
  alert_routing_labels_refreshed: '重投后重新采集路由标签',
  alert_member_added: '归并实例告警',
  alert_member_resolved: '实例告警已恢复', alert_resolved: '监控告警已恢复', event_opened: '打开事件',
  experience_confirmed: '确认经验', experience_withdrawn: '撤回经验', trial_feedback: '记录值班反馈',
  pause: '暂停', takeover: '人工接管', resume: '继续取证', rescope: '调整调查窗口',
  retry_probe: '重试单项取证', retry_probe_updated: '保存单项取证', retry_probe_missing: '单项读数仍缺失',
  note: '保存现场记录', verify: '发起复测', retry_verification: '补采本轮复测', close: '关单',
  reinvestigate: '按原窗口重新调查', latest_alert_window: '调查最新告警窗口',
  lease_expired: '后台任务中断', worker_shutdown: '服务停止时保存进度', worker_dispatch_failed: '后台任务启动失败',
  continue_evidence: '发起补查', discard_continuation: '结束补查',
  claim_incident: '认领事件', offer_handoff: '发起交接', accept_handoff: '接受交接',
  withdraw_handoff: '收回交接', take_incident: '直接接手',
};

function AuditAction({row}) {
  const {action, details} = row;
  if (action.startsWith('replay_exported:')) return '生成试点样本 · ' + action.split(':', 2)[1];
  if (action.startsWith('onboarding_view:')) return '接入验收 · 打开正式告警';
  if (action.startsWith('worker_stopped:')) return investigationIssueLabels[action.split(':', 2)[1]] || '后台任务中断';
  const label = auditActions[action] || action;
  if (!details) return label;
  if (action === 'alert_rule_assigned') return label + ' · ' + details.service;
  if (['alert_firing', 'alert_member_added', 'alert_member_resolved', 'alert_resolved'].includes(action)) {
    const description = action === 'alert_member_added' && details.kind === 'instance_retriggered' ? '实例再次触发' : label;
    return <SpaceBetween size="xxs">
      <Box>{description}{details.instance && ' · ' + details.instance}</Box>
      {details.resolved_at ? <Box color="text-body-secondary">平台恢复时间 {timeText(details.resolved_at)}</Box> :
        details.started_at && <Box color="text-body-secondary">平台触发时间 {timeText(details.started_at)}</Box>}
    </SpaceBetween>;
  }
  if (action === 'latest_alert_window') return <SpaceBetween size="xxs">
    <Box>{label}</Box>
    {details.alert && <Box color="text-body-secondary">
      {details.alert.instance} · 平台触发时间 {timeText(details.alert.started_at)}
    </Box>}
    <Box color="text-body-secondary">本轮故障窗结束于 {timeText(details.window_end)}</Box>
  </SpaceBetween>;
  if (action === 'take_incident') return <SpaceBetween size="xxs">
    <Box>{label} · 原跟进人 {details.previous_owner}</Box>
    <div style={{whiteSpace: 'pre-wrap', overflowWrap: 'anywhere'}}>{details.reason}</div>
  </SpaceBetween>;
  if (['claim_incident', 'offer_handoff', 'accept_handoff', 'withdraw_handoff'].includes(action)) {
    const owner = action === 'accept_handoff' && details.previous_owner ?
      details.previous_owner + ' → ' + details.owner : details.owner;
    const changes = (details.changes_since_offer || []).map(change => handoffChanges[change]).filter(Boolean);
    return <SpaceBetween size="xxs">
      <Box>{label}{owner && ' · ' + owner}</Box>
      {details.context?.state && <Box color="text-body-secondary">当时阶段 · {descriptions[details.context.state]?.[1]}</Box>}
      {changes.length > 0 && <Box color="text-body-secondary">{changes.join('、')}</Box>}
    </SpaceBetween>;
  }
  if (action === 'note') return <SpaceBetween size="xxs">
    <Box>{label}{details.changed_at != null && ' · 处置完成于 ' + timeText(details.changed_at)}</Box>
    {details.plan_reference && <Box color="text-body-secondary">关联建议 · {details.plan_reference.title}</Box>}
    {details.previous_changed_at != null && details.previous_changed_at !== details.changed_at &&
      <Box color="text-body-secondary">原完成时间 {timeText(details.previous_changed_at)}</Box>}
  </SpaceBetween>;
  if (action === 'verify' || action === 'close') return <SpaceBetween size="xxs">
    <Box>{label}{action === 'close' && ' · ' + details.passed_checks + ' 项必验指标达标'}
      {action === 'verify' && details.previous_verification_id && ' · 下一完整窗口'}</Box>
    <Box color="text-body-secondary">复测窗 {timeText(details.start)} 至 {timeText(details.end)}</Box>
  </SpaceBetween>;
  if (action === 'retry_verification') return <SpaceBetween size="xxs">
    <Box>{label} · 沿用 {details.retained_readings} 条读数</Box>
    {details.retry_titles?.length > 0 && <Box color="text-body-secondary">重新查询 {details.retry_titles.join('、')}</Box>}
    {details.end && <Box color="text-body-secondary">原复测窗结束于 {timeText(details.end)}</Box>}
  </SpaceBetween>;
  return label;
}

function AuditTable({endpoint, teamRequest, initial, title, columns, empty}) {
  const [pages, setPages] = useState([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const request = useRef(null);
  useEffect(() => () => request.current?.abort(), []);
  const page = pages.at(-1);
  const before = page ? page.before : initial.before;
  async function older() {
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError('');
    try {
      const separator = endpoint.includes('?') ? '&' : '?';
      const result = await teamRequest(endpoint + separator + 'before=' + before, {signal: controller.signal});
      if (!controller.signal.aborted) setPages(current => [...current, result]);
    } catch (failure) {
      if (!controller.signal.aborted) setError(failure.message);
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  return <SpaceBetween size="m">
    {error && <Alert type="error">{error}</Alert>}
    <Table items={page?.items || initial.items} trackBy="seq" columnDefinitions={columns}
      empty={<Box textAlign="center" padding="m">{empty}</Box>}
      header={<Header variant="h2" description={page ? '第 ' + (pages.length + 1) + ' 页 · 按时间倒序' : '最近操作 · 按时间倒序'}
        actions={<SpaceBetween direction="horizontal" size="xs">
          {page && <Button disabled={busy} onClick={() => {setPages([]); setError('');}}>回到最新</Button>}
          {pages.length > 1 && <Button disabled={busy} onClick={() => {setPages(pages.slice(0, -1)); setError('');}}>上一页</Button>}
          {before != null && <Button loading={busy} onClick={older}>更早记录</Button>}
        </SpaceBetween>}>{title}</Header>} />
  </SpaceBetween>;
}

const probeAuditOutcomes = {ready: '已读取', empty: '缺少数据', timeout: '读取超时', denied: '数据源拒绝',
  blocked: '权限核对未通过', failed: '读取失败', not_configured: '目标配置待检查', incomplete: '实例覆盖不全'};
const probeAuditSources = {prometheus: 'Prometheus', zabbix: 'Zabbix', cloudwatch: 'CloudWatch',
  loki: 'Loki', tempo: 'Tempo', grafana: 'Grafana'};

function ProbeAudit({endpoint, teamRequest}) {
  const [expanded, setExpanded] = useState(false);
  const [revision, setRevision] = useState(0);
  const [loaded, setLoaded] = useState(null);
  const [error, setError] = useState('');
  useEffect(() => {
    if (!expanded) return undefined;
    const controller = new AbortController();
    setLoaded(null);
    setError('');
    teamRequest(endpoint, {signal: controller.signal})
      .then(result => {if (!controller.signal.aborted) setLoaded(result);})
      .catch(failure => {if (!controller.signal.aborted) setError(failure.message);});
    return () => controller.abort();
  }, [endpoint, teamRequest, expanded, revision]);
  const timeWindow = (end, seconds) => Number.isFinite(seconds) ? timeText(end - seconds) + ' 至 ' + timeText(end) :
    '结束于 ' + timeText(end);
  return <ExpandableSection variant="container" headerText="数据源查询审计" expanded={expanded}
    onChange={({detail}) => setExpanded(detail.expanded)}>
    {expanded && <SpaceBetween size="m">
      <Button loading={!loaded && !error} onClick={() => setRevision(value => value + 1)}>刷新查询记录</Button>
      {error && <Alert type="error">{error}</Alert>}
      {loaded && <AuditTable endpoint={endpoint} teamRequest={teamRequest} initial={loaded} title="本轮数据源查询"
        empty="本轮暂无数据源查询记录。" columns={[
          {id: 'time', header: '记录时间', cell: row => timeText(row.at)},
          {id: 'actor', header: '执行身份', cell: row => row.actor},
          {id: 'source', header: '数据源与目标', cell: row => <SpaceBetween size="xxs">
            <Box>{probeAuditSources[row.datasource] || row.datasource}{row.target_id && ' · ' + row.target_id}</Box>
            <Box color="text-body-secondary">{row.scope}</Box>
          </SpaceBetween>},
          {id: 'probe', header: '查询', cell: row => <SpaceBetween size="xxs">
            <Box>{row.title}</Box>
            <StatusIndicator type={row.outcome === 'ready' ? 'success' : 'warning'}>
              {probeAuditOutcomes[row.outcome] || row.outcome}
            </StatusIndicator>
          </SpaceBetween>},
          {id: 'range', header: '查询时段', cell: row => row.baseline_end == null && row.current_end == null ? '未读取窗口' :
            <SpaceBetween size="xxs">
              {row.baseline_end != null && <Box>基线 · {timeWindow(row.baseline_end, row.window_seconds)}
                {row.baseline_outcome && ' · ' + (probeAuditOutcomes[row.baseline_outcome] || row.baseline_outcome)}</Box>}
              {row.current_end != null && <Box>观察窗 · {timeWindow(row.current_end, row.window_seconds)}
                {row.current_outcome && ' · ' + (probeAuditOutcomes[row.current_outcome] || row.current_outcome)}</Box>}
            </SpaceBetween>},
        ]}/>}
    </SpaceBetween>}
  </ExpandableSection>;
}

function EventAudit({event, teamRequest, attempt}) {
  const path = base + '/events/' + event.id;
  return <SpaceBetween size="l">
    <AuditTable endpoint={path + '/audit'} teamRequest={teamRequest} initial={{items: [...event.audit].reverse(), before: event.audit_before}}
      title="事件操作" empty="暂无操作记录。" columns={[
        {id: 'time', header: '时间', cell: item => timeText(item.at)},
        {id: 'actor', header: '执行身份', cell: item => item.actor},
        {id: 'action', header: '动作', cell: item => <AuditAction row={item}/>},
      ]}/>
    {event.service && <ProbeAudit teamRequest={teamRequest} endpoint={path + '/probe-audit' + (attempt ? '?attempt=' + attempt : '')}/>}
  </SpaceBetween>;
}

function TeamDetail({event, dashboard, onAction, onAssign, onHistory, onSource, onExperience, onTrialFeedback,
  teamRequest, busy, error, attempt, recoveryPending}) {
  const [note, setNote] = useState('');
  const [planReference, setPlanReference] = useState(null);
  const [changed, setChanged] = useState('');
  const [dispositionDraftRevision, setDispositionDraftRevision] = useState(null);
  const [windowOpen, setWindowOpen] = useState(false);
  const [followUp, setFollowUp] = useState(null);
  const [tab, setTab] = useState(event.awaiting_handoff && !event.archived ? 'handoff' :
    event.archived && (event.verification || event.verification_progress) ? 'recovery' : 'progress');
  const active = event.can_operate && !event.archived && event.state !== 'closed';
  const resumingVerification = event.resume_work === 'verify';
  const resumingRetry = event.resume_work === 'retry';
  const outdatedWindow = event.verification_window_outdated;
  const outdatedInvestigation = event.investigation_outdated;
  const configurationChanged = event.verification_configuration_changed;
  const scopeChanged = event.scope_configuration_changed;
  const metricSourceIssue = event.metric_source_issue;
  const mayResume = active && !scopeChanged && !metricSourceIssue && restartable.includes(event.state) &&
    !event.resume_requires_latest_window &&
    !((resumingVerification || resumingRetry) && configurationChanged) && !(resumingVerification && outdatedWindow);
  const continuing = event.continuing_evidence;
  const mayRetry = active && !scopeChanged && !configurationChanged && !continuing && !resumingVerification &&
    !resumingRetry && finished.includes(event.state);
  const freshWindowAt = !event.verification_outdated && event.verification_followup?.fresh_window_at;
  const verifyAvailableAt = freshWindowAt || event.verify_available_at;
  const recoveryReady = verifyAvailableAt != null && verifyAvailableAt * 1000 <= Date.now();
  const mayVerify = active && !configurationChanged && !outdatedInvestigation && !continuing && !resumingRetry
    && (!resumingVerification || outdatedWindow)
    && event.result_id && event.changed_at
    && finished.includes(event.state);
  const mayClose = active && !configurationChanged && !outdatedInvestigation && !continuing && event.state === 'complete'
    && event.recovery_status === 'recovered' && event.verification_id && event.verification?.recovery_status === 'recovered';
  const maySupplement = active && !configurationChanged && !outdatedInvestigation && event.can_retry_verification && !recoveryPending;
  const mayRecordPlan = active && !configurationChanged && !outdatedInvestigation && !continuing && Boolean(event.result_id);
  const supplement = verificationProbe => onAction({action: 'retry_verification', verification_id: event.verification_id,
    verification_probe: verificationProbe});
  const canSaveTime = finished.includes(event.state);
  const changedTime = changed ? new Date(changed) : null;
  const validTime = !changedTime || (Number.isFinite(+changedTime) && +changedTime <= Date.now());
  const reviewDisposition = Boolean(changed && dispositionDraftRevision && event.recovery_revision !== dispositionDraftRevision);
  const retryRow = (event.draft_evidence || event.investigation?.evidence || []).find(row => row.id === event.pending_retry_id);
  const retryName = retryRow ? retryRow.title + ' [' + event.pending_retry_id + ']' : event.pending_retry_id;
  const savedRows = event.verification_progress?.samples.length ?? event.checkpoint_evidence_count;
  const checkpointLabel = event.verification_progress ? '复测读数' : '调查取证记录';
  const intakeHref = event.service ? '#connections?service=' + encodeURIComponent(event.service.id) : undefined;
  const reason = scopeChanged ? 'scope_changed' : metricSourceIssue ? 'source_changed' : event.task_issue?.reason;
  const issue = reason ? {...event.task_issue, reason} : null;
  const alertInstances = event.alert_instance_activity?.length ? event.alert_instance_activity : event.alert_instances || [];
  const alertChange = event.alert_window_change;
  const alertChangeInstance = alertChange?.instance || event.alert_latest_joined_instance;
  const alertChangeStarted = alertChange?.started_at || event.alert_latest_joined_started_at;
  const requeuedAndRunning = issue?.reason === 'worker_requeued' && ['running', 'verifying', 'retrying'].includes(event.state);
  const issueLabel = requeuedAndRunning ? '后台已接续上次取证' : investigationIssueLabels[issue?.reason];
  const staleEvidence = ['scope_changed', 'source_changed'].includes(issue?.reason);
  const mayReinvestigate = active && !continuing && (finished.includes(event.state) || event.state === 'pending');
  const latestWindowReady = event.latest_alert_window_available_at != null &&
    event.latest_alert_window_available_at * 1000 <= Date.now();
  const retryFailedId = issue?.task === 'retry' && event.last_retry?.evidence_id;
  let issueAction;
  if (staleEvidence && mayReinvestigate) {
    issueAction = <Button loading={busy} onClick={() => onAction({action: 'reinvestigate'})}>按原窗口重新调查</Button>;
  } else if (['alert_route_changed', 'source_unavailable'].includes(issue?.reason) && intakeHref) {
    issueAction = <Button href={intakeHref}>核对监控接入</Button>;
  } else if (issue?.reason === 'worker_exhausted') {
    issueAction = <Button href="#monitor">查看工作台运行状态</Button>;
  } else if (retryFailedId && mayRetry && !staleEvidence) {
    issueAction = <Button loading={busy} onClick={() => onAction({action: 'retry_probe', evidence_id: retryFailedId})}>重试该项</Button>;
  }
  async function saveNote() {
    if (await onAction({action: 'note', note, changed_at: changedTime?.toISOString(),
      recovery_revision: changedTime ? dispositionDraftRevision : undefined,
      plan_reference: planReference && {result_id: planReference.result_id, section: planReference.section}})) {
      setNote('');
      setChanged('');
      setDispositionDraftRevision(null);
      setPlanReference(null);
    }
  }
  async function beginFollowUp() {
    if (await onAction({action: 'continue_evidence', focus: followUp})) {
      setFollowUp(null);
      setTab('progress');
    }
  }
  return <SpaceBetween size="l">
    <IncidentSummary detail={event} scope={binding(event)} onEvidence={event.service ? () => setTab('evidence') : undefined}
      onRecovery={event.service ? () => setTab('recovery') : undefined} />
    {!event.archived && issueLabel && !(issue.reason === 'alert_window_changed' && outdatedInvestigation)
      ? <Alert type={issue.reason === 'worker_requeued' ? 'info' : 'warning'}
      header={issueLabel} action={issueAction}>
      <SpaceBetween size="xs">
        {issue.at && <Box color="text-body-secondary">
          {({verify: '复测', retry: '单项重试', investigate: '调查'})[issue.task]} · {timeText(issue.at)}
        </Box>}
        {(metricSourceIssue || event.message) && ['source_changed', 'source_unavailable', 'workflow_failed'].includes(issue.reason) &&
          <Box>{metricSourceIssue || event.message}</Box>}
        <Box>{staleEvidence && continuing ? '请先结束补查并返回上一轮，再按现有配置重新调查。' :
          requeuedAndRunning ? '可以在「调查进度」查看当前正在执行的步骤。' : issueGuidance[issue.reason]}</Box>
      </SpaceBetween>
    </Alert> : event.message && <Alert type={event.state === 'failed' ? 'error' : 'warning'}>{event.message}</Alert>}
    {event.archived && <Alert type="info">正在查看保留的历史证据。复测和关闭操作使用当前调查。</Alert>}
    {event.service && !event.archived && !event.can_operate && <Alert type="info">
      当前账号仅可查看此服务的调查和复测记录。
    </Alert>}
    {event.alert_status === 'resolved' && <Alert type="info">
      接收到告警平台的恢复通知{event.alert_resolved_at ? ' · ' + timeText(event.alert_resolved_at) : ''}。事件的验收状态以复测结果为准。
    </Alert>}
    {event.alert_last_seen_at != null && <Container header={<Header variant="h2">告警记录</Header>}>
      <SpaceBetween size="m">
        <ColumnLayout columns={3} variant="text-grid">
          <div><Box fontWeight="bold">首次触发</Box><Box>{timeText(event.alert_first_started_at || event.alert_started_at)}</Box></div>
          <div><Box fontWeight="bold">最近收到通知</Box><Box>{timeText(event.alert_last_seen_at)}</Box></div>
          <div><Box fontWeight="bold">触发通知次数</Box><Box>{event.alert_firing_count}</Box></div>
        </ColumnLayout>
        {alertInstances.length > 0 && <Table variant="embedded" items={alertInstances} trackBy="name"
          header={<Header variant="h3" description={(event.alert_instance_activity_truncated || event.alert_instances_truncated)
            ? '仅显示前 20 个实例，触发中的实例优先。' : undefined}>关联实例</Header>}
          columnDefinitions={[
            {id: 'instance', header: '实例', cell: row => row.name},
            {id: 'state', header: '告警平台状态', cell: row => <StatusIndicator type={row.active ? 'warning' : 'success'}>
              {row.active ? '触发中' : '已收到恢复通知'}
            </StatusIndicator>},
            {id: 'started', header: '触发时间', cell: row => <SpaceBetween size="xxs">
              <Box>{timeText(row.first_started_at)}</Box>
              {row.last_started_at > row.first_started_at &&
                <Box color="text-body-secondary">再触发 {timeText(row.last_started_at)}</Box>}
            </SpaceBetween>},
            {id: 'last_seen', header: '最近收到通知', cell: row => timeText(row.last_seen_at)},
            {id: 'last_resolved', header: '最近恢复时间', cell: row => <SpaceBetween size="xxs">
              <Box>{timeText(row.last_resolved_at)}</Box>
              {row.active && row.last_resolved_at != null && <Box color="text-body-secondary">前次恢复</Box>}
            </SpaceBetween>},
            {id: 'firing_count', header: '触发通知数', cell: row => row.firing_count ?? '—'},
          ]}/>}
      </SpaceBetween>
    </Container>}
    {event.investigation_outdated && <Alert type="warning"
      header={alertChange?.kind === 'instance_retriggered' ? '已恢复的实例再次触发告警' : '当前事件收到新告警'}
      action={mayReinvestigate && <Button disabled={!latestWindowReady} loading={busy}
        onClick={() => onAction({action: 'latest_alert_window'})}>调查最新告警窗口</Button>}>
      <SpaceBetween size="xs">
        {alertChangeInstance && alertChangeStarted &&
          <Box>{alertChangeInstance} · 平台触发于 {timeText(alertChangeStarted)}
            {alertChange?.received_at && ' · 工作台收到于 ' + timeText(alertChange.received_at)}</Box>}
        <Box>先调查覆盖新增告警的故障窗，再复测或关单。新调查沿用原窗口长度和基线偏移，原读数可在调查历史查看。</Box>
        {!latestWindowReady && event.latest_alert_window_available_at &&
          <Box>{timeText(event.latest_alert_window_available_at)} 后可查到覆盖新增告警触发时间的窗口。</Box>}
        {active && !mayReinvestigate && <Box>{continuing ? '请先结束原窗口的补查。' :
          '当前取证保存后，可发起新一轮调查。'}</Box>}
      </SpaceBetween>
    </Alert>}
    {event.assignment_review && <AssignmentReview event={event} onAssign={onAssign} busy={busy}/>}
    {event.assignment && <Container header={<Header variant="h2">归属记录</Header>}>
      <SpaceBetween size="xs">
        <Box>{event.assignment.by} · {timeText(event.assignment.at)} · {routeReason(event.assignment.previous_status)}</Box>
        <Box>{event.assignment.reason}</Box>
      </SpaceBetween>
    </Container>}
    {!event.archived && ['pausing', 'paused', 'human', 'failed'].includes(event.state) &&
      <Alert type="info" header={{pausing: '等待当前步骤到达保存点', paused: '已暂停', human: '已由值班员接管',
        failed: '中断后的保存点'}[event.state]}>
        <SpaceBetween size="xs">
          {retryName && <Box>当前单项取证 · {retryName}</Box>}
          {savedRows != null && <Box>已保存 {savedRows} 条{checkpointLabel}。
            {outdatedInvestigation ? '开始新调查后可在调查历史查看。' : '继续时沿用已保存的数据。'}</Box>}
          {event.state === 'pausing' && <Box>当前取证步骤到达保存点后停止执行。</Box>}
          {event.state === 'human' && <Box>可记录现场处置。准备好之后，可继续取证。</Box>}
          {savedRows == null && !retryName && event.state !== 'pausing' &&
            <Box>{event.investigation ? '已保存完整调查，可在「证据与建议」查看。' : '当前还没有可沿用的取证记录。'}</Box>}
        </SpaceBetween>
      </Alert>}
    {continuing && <Alert type="info">补查沿用原服务和时间窗。上一轮报告仍可查看，补查结束后再复测。</Alert>}
    {active && <SpaceBetween direction="horizontal" size="s">
      {pausable.includes(event.state) && <Button loading={busy} onClick={() => onAction({action: 'pause'})}>暂停</Button>}
      {(pausable.includes(event.state) || event.state === 'pausing') &&
        <Button loading={busy} onClick={() => onAction({action: 'takeover'})}>人工接管</Button>}
      {mayResume && <Button loading={busy} onClick={() => onAction({action: 'resume'})}>
        {resumingVerification ? '继续复测' : resumingRetry ? '继续单项重试' :
          continuing ? '继续补查' : event.state === 'pending' ? '开始调查' : '继续调查'}
      </Button>}
      {continuing && finished.includes(event.state) &&
        <Button loading={busy} onClick={() => onAction({action: 'discard_continuation'})}>结束补查并返回上一轮</Button>}
      {!staleEvidence && !continuing && (event.state === 'failed' || event.last_retry?.outcome === 'failed') && <Button loading={busy}
        onClick={() => onAction({action: 'reinvestigate'})}>按原窗口重新调查</Button>}
      {!continuing && (finished.includes(event.state) || event.state === 'pending') &&
        <Button disabled={busy} onClick={() => setWindowOpen(true)}>调整调查窗口</Button>}
    </SpaceBetween>}
    {windowOpen && <WindowEditor event={event} busy={busy} error={error} onAction={onAction} onDismiss={() => setWindowOpen(false)}/>}
    {followUp !== null && <Modal visible header="沿用证据补查" onDismiss={() => !busy && setFollowUp(null)}
      footer={<Box float="right"><SpaceBetween size="xs" direction="horizontal">
        <Button disabled={busy} onClick={() => setFollowUp(null)}>取消</Button>
        <Button variant="primary" loading={busy} disabled={followUp.length > 160} onClick={beginFollowUp}>开始补查</Button>
      </SpaceBetween></Box>}>
      <SpaceBetween size="m">
        <Box>沿用原服务、基线和故障窗。Agent 会从已有读数出发，选择尚未执行的查询。</Box>
        {error && <Alert type="error">{error}</Alert>}
        <FormField label="优先核查（选填）" errorText={followUp.length > 160 ? '最多 160 字。' : undefined}>
          <Textarea value={followUp} rows={3} onChange={({detail}) => setFollowUp(detail.value)}
            placeholder="例如，核对发布后是否只有某个依赖变慢。" />
        </FormField>
      </SpaceBetween>
    </Modal>}
    {event.service && !event.archived && <LiveInvestigationStatus detail={event} />}
    <Tabs activeTabId={event.service ? tab : 'audit'} onChange={({detail}) => setTab(detail.activeTabId)} tabs={[
      ...(event.service ? [{id: 'progress', label: '调查进度', content: <SpaceBetween size="l">
        {event.model_calls?.length > 0 && <ModelUsage calls={event.model_calls}/>}
        <Container>{!event.archived && tab === 'progress' ? <LiveTeamTimeline event={event} teamRequest={teamRequest}/> :
          <Timeline events={event.events}/>}</Container>
      </SpaceBetween>},
      {id: 'evidence', label: '证据与建议', content: <SpaceBetween size="l">
        {event.can_continue_evidence && !continuing &&
          <Button variant="primary" onClick={() => setFollowUp('')}>沿用证据补查</Button>}
        <IncidentEvidence detail={event} dashboard={dashboard} retryBusy={busy}
          intakeHref={intakeHref}
          onRecovery={() => setTab('recovery')}
          onRecordPlan={mayRecordPlan ? (section, step) => {
            setPlanReference({result_id: event.result_id, section, title: step.title});
            setTab('recovery');
          } : undefined}
          onRetry={mayRetry ? id => onAction({action: 'retry_probe', evidence_id: id}) : undefined}/>
        <ExperienceMatches entries={event.related_experience} onSource={onSource}/>
        {event.investigation?.runbooks?.length > 0 && <Container
          header={<Header variant="h2" description="这些手册提供排查线索。故障判断以现场监控证据为准。">手册引用</Header>}>
          <RunbookResults matches={event.investigation.runbooks} />
        </Container>}
      </SpaceBetween>},
      {id: 'recovery', label: '处置及复测', content: <SpaceBetween size="l">
        {configurationChanged && !scopeChanged && !metricSourceIssue && <Alert type="warning" header="服务范围或验收规则已变更"
          action={active && !continuing && finished.includes(event.state) &&
            <Button loading={busy} onClick={() => onAction({action: 'reinvestigate'})}>按原窗口重新调查</Button>}>
          先按现有配置重新调查，再发起复测。原有证据保留在事件和调查历史中。
        </Alert>}
        <Container header={<Header variant="h2">处置记录</Header>}><SpaceBetween size="m">
          {event.notes.map((item, index) => {
            const reference = item.plan_reference;
            const currentPlan = reference?.result_id === event.result_id;
            const recordedAttempt = reference && !currentPlan && event.history.find(attempt => attempt.result_id === reference.result_id);
            return <div key={index} className="note">
              <span>{timeText(item.at)} · {item.actor}</span><div>{item.text}</div>
              {reference && <DispositionPlanReference reference={reference}
                onOpen={currentPlan ? () => setTab('evidence') : recordedAttempt ? () => onHistory(recordedAttempt.attempt_id) : undefined} />}
            </div>;
          })}
          {event.changed_at && <Box>处置完成时间 {timeText(event.changed_at)}</Box>}
          {active && event.result_id && !event.changed_at && <Box>填写并保存处置完成时间后才能发起复测。</Box>}
          {!configurationChanged && !outdatedInvestigation && verifyAvailableAt && !recoveryReady && <StatusIndicator type="pending">
            {freshWindowAt ? '等待下一完整窗口' : '等待处置后的完整窗口'}，可在 {timeText(verifyAvailableAt)} 后复测
          </StatusIndicator>}
          {active && <>
            {planReference && <Alert type="info" header="关联建议" action={
              <Button onClick={() => setPlanReference(null)}>清除关联</Button>}>
              {planReference.title}{planReference.result_id !== event.result_id && ' · 来自历史调查'}
            </Alert>}
            <FormField label="现场补充或处置动作"><Textarea rows={3} value={note}
              onChange={({detail}) => setNote(detail.value)}/></FormField>
            <FormField label="处置完成时间（用于复测）"
              description={canSaveTime ? undefined : '暂停当前步骤后可设置完成时间。'}
              errorText={validTime ? undefined : '处置完成时间不能晚于当前。'}>
              <input type="datetime-local" step="1" aria-label="处置完成时间" className="date-field" value={changed}
                disabled={!canSaveTime} onChange={input => {
                  const value = input.target.value;
                  setChanged(value);
                  setDispositionDraftRevision(previous => value ? previous || event.recovery_revision : null);
                }}/>
            </FormField>
            {reviewDisposition && <Alert type="warning" header="处置或调查记录已更新"
              action={<Button disabled={busy || !canSaveTime}
                onClick={() => setDispositionDraftRevision(event.recovery_revision)}>核对后保留草稿</Button>}>
              当前事件已有更新。请核对上方记录和草稿里的完成时间，再保存。
            </Alert>}
            <Button disabled={!note.trim() || !validTime || reviewDisposition || Boolean(changed && !canSaveTime)} loading={busy}
              onClick={saveNote}>保存记录</Button>
          </>}
          {mayVerify && changed && <Box color="text-body-secondary">请先保存或清空正在编辑的处置完成时间。</Box>}
          {mayVerify && <Button variant="primary" loading={busy} disabled={!recoveryReady || Boolean(changed) || recoveryPending} onClick={() =>
            onAction({action: 'verify', recovery_revision: event.recovery_revision,
              verification_id: freshWindowAt ? event.verification_id : undefined})}>
            {freshWindowAt ? '用下一完整窗口复测' : outdatedWindow || event.verification_id ? '用新窗口复测' : '复测恢复'}
          </Button>}
          {mayResume && resumingVerification &&
            <Button variant="primary" loading={busy} onClick={() => onAction({action: 'resume'})}>继续复测</Button>}
          {maySupplement && <Button loading={busy} onClick={() => supplement()}>补采本轮缺测指标</Button>}
        </SpaceBetween></Container>
        <IncidentRecovery detail={event} dashboard={dashboard}
          intakeHref={intakeHref}
          onRetryVerification={maySupplement ? supplement : undefined} retryBusy={busy}
          closeAction={mayClose && <Button variant="primary" loading={busy} disabled={recoveryPending}
            onClick={() => onAction({action: 'close', verification_id: event.verification_id})}>依据本轮复测关单</Button>}
          onAdjustWindow={active && !busy && !continuing && canSaveTime ? () => setWindowOpen(true) : undefined}/>
        {event.state === 'closed' && !event.archived &&
          <ExperienceReview event={event} teamRequest={teamRequest} onSave={onExperience}/>}
      </SpaceBetween>},
      {id: 'handoff', label: '交接', content: <SpaceBetween size="l">
        <ShiftAssignment event={event} active={active} onAction={onAction} busy={busy} error={error}
          onProgress={() => setTab('progress')} onRecovery={() => setTab('recovery')}/>
        <IncidentHandoff detail={event} onRecovery={() => setTab('recovery')}
          eventHref={event.service && !event.archived ? '#events/' + event.id : undefined}
          stage={descriptions[event.state]?.[1] || '待处理'}/>
        {event.can_rate_trial && <TrialFeedback event={event} teamRequest={teamRequest} onSave={onTrialFeedback}/>}
      </SpaceBetween>},
      ...(event.can_export_replay ? [{id: 'acceptance', label: '验收资料',
        content: <TeamReplayExport event={event} teamRequest={teamRequest}/>}]: []),
      ...(event.history.length ? [{id: 'history', label: '调查历史', content: <Table items={[...event.history].reverse()} trackBy="attempt_id"
        columnDefinitions={[
          {id: 'reason', header: '归档原因', cell: item => ({
            window: '调整时间窗', retry: '单项证据更新', verification_retry: '复测补采', reinvestigate: '按原窗口重新调查',
            latest_alert_window: '调查最新告警窗口',
            verification: '重新复测', disposition_time: '更正处置时间', continuation: '沿用证据补查',
            continuation_discarded: '结束补查',
          })[item.reason] || item.reason},
          {id: 'archived', header: '归档时间', cell: item => timeText(item.archived_at)},
          {id: 'anchor', header: '故障窗结束', cell: item => timeText(item.anchor) + ' · ' + item.window},
          {id: 'verification', header: '复测', cell: item => {
            const status = descriptions[item.recovery_status];
            return status ? <SpaceBetween size="xs">
              <StatusIndicator type={status[0]}>{status[1]}</StatusIndicator>
              {item.verification_anchor && <Box color="text-body-secondary">{timeText(item.verification_anchor)}</Box>}
            </SpaceBetween> : item.verification_sample_count ? '已保存 ' + item.verification_sample_count + ' 条读数' : '—';
          }},
          {id: 'open', header: '证据', cell: item => <Button variant="inline-link"
            onClick={() => onHistory(item.attempt_id)}>查看该轮</Button>},
        ]}/>}] : [])] : []),
      {id: 'audit', label: '操作记录', content: <EventAudit event={event} teamRequest={teamRequest} attempt={attempt}/>}
    ]}/>
  </SpaceBetween>;
}

export default function TeamDesk({teamRequest, authenticated, dashboard, agent,
  preferredService, onAgent, onEvents, selected}) {
  const [attempt, setAttempt] = useState('');
  const [detail, setDetail] = useState(null);
  const [receivers, setReceivers] = useState([]);
  const [queueMode, setQueueMode] = useState('open');
  const [queueService, setQueueService] = useState('');
  const [pages, setPages] = useState([]);
  const [loadedPage, setLoadedPage] = useState(null);
  const [services, setServices] = useState([]);
  const [servicesReady, setServicesReady] = useState(false);
  const [service, setService] = useState(preferredService || '');
  const [question, setQuestion] = useState('');
  const [at, setAt] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [readError, setReadError] = useState('');
  const [refreshWarning, setRefreshWarning] = useState('');
  const [recoverySubmission, setRecoverySubmission] = useState(null);
  const recoveryPending = Boolean(recoverySubmission && !attempt && recoverySubmission.event === selected);
  const actionRevision = useRef(0);
  const manualSubmission = useRef(null);
  const noteSubmission = useRef(null);
  const serviceChoices = services.filter(item => item.can_operate);

  useEffect(() => {
    setDetail(null);
    setReceivers([]);
    setQueueMode('open');
    setQueueService('');
    setPages([]);
    setLoadedPage(null);
    setAttempt('');
    setServices([]);
    setServicesReady(false);
    setError('');
    setReadError('');
    setRefreshWarning('');
    setRecoverySubmission(null);
    if (!authenticated) return undefined;
    const controller = new AbortController();
    teamRequest('/api/pilot/services', {signal: controller.signal}).then(items => {
      if (!controller.signal.aborted) {
        setServices(items);
        setServicesReady(true);
      }
    }).catch(error => {if (!controller.signal.aborted) setError(error.message);});
    return () => controller.abort();
  }, [teamRequest, authenticated]);

  useEffect(() => {
    setAttempt('');
    setDetail(null);
    setError('');
    setReadError('');
    setRefreshWarning('');
  }, [selected]);

  const cursor = pages.at(-1) || '';
  const reviewQueue = queueMode === 'unassigned';
  const queueParams = new URLSearchParams({limit: '30'});
  if (!reviewQueue) {
    queueParams.set('mode', queueMode);
    if (queueService) queueParams.set('service', queueService);
  }
  if (cursor) queueParams.set('before', cursor);
  const queuePath = base + '/events/' + (reviewQueue ? 'unassigned' : 'queue') + '?' + queueParams.toString();
  const visiblePage = loadedPage?.path === queuePath ? loadedPage.data : null;
  const eventPage = visiblePage || emptyQueue;

  useEffect(() => {
    if (!authenticated || (agent && !selected)) return undefined;
    const controller = new AbortController();
    let loading = false;
    let timeline = [];
    async function refresh() {
      if (loading || document.visibilityState === 'hidden') return;
      loading = true;
      const revision = actionRevision.current;
      try {
        if (selected) {
          const path = base + '/events/' + selected + (attempt ? '/history/' + attempt : '');
          const after = !attempt && timeline.at(-1)?.seq;
          const result = await teamRequest(after ? path + '?after=' + after : path, {signal: controller.signal});
          if (!controller.signal.aborted && revision === actionRevision.current) {
            if (result.timeline_reset !== false) timeline = result.events;
            else if (result.events.length) timeline = [...timeline, ...result.events];
            setDetail({...result, events: timeline});
            setReadError('');
            setRefreshWarning('');
          }
        } else {
          const result = await teamRequest(queuePath, {signal: controller.signal});
          if (!controller.signal.aborted) {
            setLoadedPage({path: queuePath, data: result});
            setReadError('');
            setRefreshWarning('');
          }
        }
      } catch (error) {
        if (!controller.signal.aborted && revision === actionRevision.current) {
          if (isTemporaryConnectionError(error)) {
            setReadError('');
            setRefreshWarning('连接暂时中断，正在重试。页面显示最近一次读取的记录。');
            return;
          }
          setRefreshWarning('');
          timeline = [];
          setDetail(null);
          setLoadedPage(null);
          setReadError(error.message);
        }
      } finally {loading = false;}
    }
    document.addEventListener('visibilitychange', refresh);
    window.addEventListener('pageshow', refresh);
    refresh();
    const timer = attempt ? null : setInterval(refresh, selected ? 1800 : 5000);
    return () => {
      controller.abort();
      clearInterval(timer);
      document.removeEventListener('visibilitychange', refresh);
      window.removeEventListener('pageshow', refresh);
    };
  }, [teamRequest, authenticated, selected, attempt, agent, queuePath]);

  useEffect(() => {
    if (!authenticated || selected || agent) return undefined;
    const controller = new AbortController();
    let pending = false;
    async function refreshReceivers() {
      if (pending) return;
      pending = true;
      try {
        const result = await teamRequest(base + '/receivers', {signal: controller.signal});
        if (!controller.signal.aborted) setReceivers(result);
      } catch (failure) {
        if (!controller.signal.aborted && !isTemporaryConnectionError(failure)) setReceivers([]);
      } finally {
        pending = false;
      }
    }
    refreshReceivers();
    const timer = setInterval(refreshReceivers, 5000);
    return () => {controller.abort(); clearInterval(timer);};
  }, [teamRequest, authenticated, selected, agent]);

  async function action(body) {
    const isRecovery = recoveryActions.includes(body.action);
    if (busy || (isRecovery && recoveryPending && !body.submission_id)) return false;
    let requestBody = body;
    setBusy(true); setError('');
    actionRevision.current += 1;
    try {
      if (body.action === 'note') {
        requestBody = {...body, submission_id: submissionId(noteSubmission, {
          event: selected, note: body.note, changed_at: body.changed_at, plan_reference: body.plan_reference,
        })};
      } else if (isRecovery && !body.submission_id) {
        requestBody = {...body, submission_id: newSubmissionId()};
      }
      const result = await teamRequest(base + '/events/' + selected + '/actions', {body: requestBody});
      if (requestBody.submission_id === noteSubmission.current?.id && body.action === 'note') noteSubmission.current = null;
      if (isRecovery) setRecoverySubmission(current => current?.body.submission_id === requestBody.submission_id ? null : current);
      actionRevision.current += 1;
      setDetail(previous => {
        if (previous?.id !== result.id || previous.archived) return previous;
        const reset = ['rescope', 'reinvestigate', 'latest_alert_window'].includes(body.action) ?
          {events: [], model_calls: [], related_experience: [], draft_evidence: null, draft_hypotheses: [], investigation: null,
            resume_requires_latest_window: false,
            checkpoint_evidence_count: null,
            verification: null, verification_progress: null, scope_configuration_changed: false,
            verification_configuration_changed: false, metric_source_issue: null,
            verification_window_outdated: false, verification_followup: null, can_retry_verification: false, verification_retry_probes: [],
            verify_available_at: null} : {};
        const timeChanged = previous.changed_at !== result.changed_at;
        const verificationStarted = (body.action === 'verify' || body.action === 'retry_verification') &&
          previous.recovery_revision !== result.recovery_revision;
        const clearVerification = previous.verification_id !== result.verification_id || verificationStarted || timeChanged;
        return {...previous, ...result, ...(clearVerification && {verification: null, verification_progress: null,
          verification_followup: null, verification_window_outdated: false, can_retry_verification: false, verification_retry_probes: []}),
          ...(timeChanged && {verify_available_at: null}), ...reset};
      });
      return true;
    } catch (error) {
      const temporary = isTemporaryConnectionError(error);
      if (isRecovery && temporary) {
        setRecoverySubmission({event: selected, body: requestBody});
      } else {
        if (isRecovery) setRecoverySubmission(current => current?.body.submission_id === requestBody.submission_id ? null : current);
        setError(body.action === 'note' && temporary ?
          '连接暂时中断，保存结果尚未确认。可用当前内容再次点击「保存记录」。' : error.message);
      }
      return false;
    }
    finally {setBusy(false);}
  }
  async function assign(body) {
    setBusy(true); setError('');
    actionRevision.current += 1;
    try {
      const result = await teamRequest(base + '/events/' + selected + '/assign', {body});
      actionRevision.current += 1;
      setDetail(previous => previous?.id === result.id ? {...previous, ...result, assignment_review: null} : previous);
    } catch (failure) {setError(failure.message);}
    finally {setBusy(false);}
  }
  const failure = error || readError ?
    <Alert type="error" dismissible onDismiss={() => error ? setError('') : setReadError('')}>{error || readError}</Alert> :
    refreshWarning && <Alert type="warning">{refreshWarning}</Alert>;
  if (!authenticated) return <SpaceBetween size="m"><Header variant="h1">团队事件工作台</Header>
    <Alert type="info">在右上角连接公司账号，查看授权的事件与服务。</Alert>
  </SpaceBetween>;
  if (selected) return <SpaceBetween size="l">
    <Header variant="h1" description={detail && [source(detail.source), binding(detail), detail.receiver].filter(Boolean).join(' · ')}
      actions={<Button onClick={() => {if (attempt) setAttempt(''); else onEvents(); setDetail(null);}}>
        {attempt ? '返回当前调查' : '返回'}
      </Button>}>
      {detail?.title || '事件详情'}
    </Header>
    {failure}
    {recoveryPending && <Alert type="warning" header={auditActions[recoverySubmission.body.action] + ' · 尚未收到回执'}
      action={<Button loading={busy} onClick={() => action(recoverySubmission.body)}>重试原操作</Button>}>
      重试沿用原提交。如果工作台已经受理，会直接返回当前状态。
    </Alert>}
    {detail?.id === selected ? <><EventStatus event={detail}/><TeamDetail key={detail.id + ':' + attempt} event={detail} dashboard={dashboard} error={error} attempt={attempt}
      recoveryPending={recoveryPending}
      onAction={action} onAssign={assign} onHistory={id => {setDetail(null); setAttempt(id);}} teamRequest={teamRequest}
      onSource={id => {setDetail(null); setAttempt(''); onEvents(id);}}
      onTrialFeedback={(id, feedback) => {
        actionRevision.current += 1;
        setDetail(previous => previous?.id === id && !previous.archived ? {...previous, trial_feedback: feedback} : previous);
      }}
      onExperience={(id, history) => {
        actionRevision.current += 1;
        setDetail(previous => previous?.id === id && !previous.archived ? {...previous, experience_history: history} : previous);
      }} busy={busy}/></> :
      !error && !readError && !refreshWarning && <StatusIndicator type="loading">读取事件</StatusIndicator>}
  </SpaceBetween>;
  if (agent) {
    const choices = serviceChoices.map(item => ({value: item.id, label: item.name, description: item.id}));
    const selectedService = choices.find(item => item.value === service) || null;
    return <SpaceBetween size="l">
      <Header variant="h1" actions={<Button onClick={onEvents}>事件工作台</Button>}>发起团队调查</Header>
      {failure}
      {servicesReady && choices.length === 0 ? <Alert type="info">当前账号没有可发起调查的服务，可在事件工作台查看已授权的记录。</Alert> :
      <Container><form onSubmit={async event => {
        event.preventDefault();
        if (!selectedService || !question.trim() || busy) return;
        setBusy(true); setError('');
        try {
          const body = {service, question, at: at ? new Date(at).toISOString() : null};
          const id = submissionId(manualSubmission, body);
          const result = await teamRequest(base + '/events', {body: {...body, submission_id: id}});
          if (manualSubmission.current?.id === id) manualSubmission.current = null;
          onEvents(result.id);
        } catch (error) {
          setError(isTemporaryConnectionError(error) ? '连接暂时中断，提交结果尚未确认。可用当前内容再次发起调查。' : error.message);
        }
        finally {setBusy(false);}
      }}><SpaceBetween size="m">
        <FormField label="服务"><Select options={choices} selectedOption={selectedService}
          onChange={({detail}) => setService(detail.selectedOption.value)} placeholder="选择有权限的服务"/></FormField>
        <FormField label="调查问题"><Textarea rows={3} value={question} onChange={({detail}) => setQuestion(detail.value)}/></FormField>
        <FormField label="故障时间（选填）">
          <input type="datetime-local" aria-label="故障时间" className="date-field" value={at} onChange={event => setAt(event.target.value)}/>
        </FormField>
        <Button variant="primary" formAction="submit" loading={busy} disabled={!selectedService || !question.trim()}>开始调查</Button>
      </SpaceBetween></form></Container>}
    </SpaceBetween>;
  }
  const filters = [{value: '', label: '全部授权服务'}, ...services.map(item =>
    ({value: item.id, label: item.name, description: item.id}))];
  const changeQueue = (mode, scope = queueService) => {
    setQueueMode(mode);
    setQueueService(scope);
    setPages([]);
    setError('');
    setReadError('');
    setRefreshWarning('');
  };
  return <SpaceBetween size="l">
    <Header variant="h1" actions={serviceChoices.length > 0 && <Button variant="primary" onClick={onAgent}>发起调查</Button>}>团队事件工作台</Header>
    {failure}
    <Table items={eventPage.items} trackBy="id" loading={!visiblePage && !error && !readError && !refreshWarning} loadingText="读取事件"
      filter={<SpaceBetween size="s" direction="horizontal">
        <SegmentedControl label="事件范围" selectedId={queueMode}
          options={receivers.length || reviewQueue ? [...queueModes, {id: 'unassigned', text: '待归属'}] : queueModes}
          onChange={({detail}) => changeQueue(detail.selectedId)}/>
        {!reviewQueue && services.length > 0 && <Select ariaLabel="按服务筛选" options={filters}
          selectedOption={filters.find(option => option.value === queueService) || filters[0]} filteringType="auto"
          onChange={({detail}) => changeQueue(queueMode, detail.selectedOption.value)}/>}
      </SpaceBetween>}
      header={<Header counter={visiblePage && '(' + eventPage.total + ')'}>
        {reviewQueue ? '待归属告警' : '事件'}
      </Header>}
      columnDefinitions={[
        {id: 'title', header: '标题', cell: item => <Link href={'#events/' + item.id}>{item.title}</Link>},
        {id: 'scope', header: '服务与环境', cell: binding},
        {id: 'source', header: '来源', cell: item => source(item.source)},
        {id: 'state', header: '状态', cell: item => <EventStatus event={item}/>},
        ...(!reviewQueue ? [{id: 'assignee', header: '跟进人', cell: item => item.awaiting_handoff ?
          <><Box>{item.assignee}</Box><StatusIndicator type="pending">待接班</StatusIndicator></> :
          item.assignee || (item.state === 'closed' ? '—' : '待认领')}] : []),
        {id: 'created', header: '收到时间', cell: item => timeText(item.created)},
      ]} empty={<Box textAlign="center">{!visiblePage ? '暂未取得事件列表。' :
        cursor ? '本页已无符合条件的事件。' : emptyQueueText[queueMode]}</Box>}/>
    {(pages.length > 0 || eventPage.next) && <SpaceBetween direction="horizontal" size="s">
      {pages.length > 1 && <Button onClick={() => changeQueue(queueMode)}>第一页</Button>}
      <Button disabled={!pages.length} onClick={() => {
        setPages(items => items.slice(0, -1)); setError(''); setReadError(''); setRefreshWarning('');
      }}>上一页</Button>
      <Button disabled={!eventPage.next || eventPage.next === cursor}
        onClick={() => {
          setPages(items => [...items, eventPage.next]); setError(''); setReadError(''); setRefreshWarning('');
        }}>下一页</Button>
    </SpaceBetween>}
    {receivers.length > 0 && <Container><ExpandableSection headerText="告警接入状态">
      <Table items={receivers} trackBy="id" columnDefinitions={[
        {id: 'receiver', header: '接入', cell: item => item.id + ' · ' + source(item.provider)},
        {id: 'last', header: '最近接收', cell: item => timeText(item.receipt?.at)},
        {id: 'matching', header: '已归属 / 待归属', cell: item => item.receipt ? item.receipt.matched + ' / ' + item.receipt.pending : '—'},
        {id: 'rejected', header: '格式无效 / 重复', cell: item => item.receipt ? item.receipt.invalid + ' / ' + item.receipt.duplicate : '—'},
        {id: 'reasons', header: '最近原因', cell: item => <SpaceBetween size="xs">
          {reasonCounts(item.receipt) || '—'}
          {item.receipt?.last_truncation && <Box color="text-status-warning">
            {timeText(item.receipt.last_truncation.at)} · 发送端截断 {item.receipt.last_truncation.omitted} 条
          </Box>}
          {item.rejection && <Box color="text-body-secondary">{timeText(item.rejection.at)} · {routeReason(item.rejection.reason)}</Box>}
        </SpaceBetween>},
      ]}/>
    </ExpandableSection></Container>}
  </SpaceBetween>;
}
