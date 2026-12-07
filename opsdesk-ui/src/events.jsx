import React, {useEffect, useRef, useState} from 'react';
import Alert from '@cloudscape-design/components/alert';
import Badge from '@cloudscape-design/components/badge';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Container from '@cloudscape-design/components/container';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import FormField from '@cloudscape-design/components/form-field';
import Header from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import Link from '@cloudscape-design/components/link';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Table from '@cloudscape-design/components/table';
import Tabs from '@cloudscape-design/components/tabs';
import Textarea from '@cloudscape-design/components/textarea';
import Toggle from '@cloudscape-design/components/toggle';
import {api, isTemporaryConnectionError} from './http';
import {assessmentStatus, gapStatus, IncidentEvidence, IncidentHandoff, IncidentRecovery, IncidentSummary} from './event-evidence';
import {entryOptions, RunbookResults} from './settings';
import Coverage from './coverage';

const stateLabels = {
  queued: ['pending', '等待调查'], running: ['in-progress', '调查中'], pausing: ['pending', '等待暂停'],
  paused: ['stopped', '已暂停'], human: ['info', '人工接管'], verifying: ['in-progress', '复测中'],
  complete: ['success', '已完成'], failed: ['error', '调查中断'], closed: ['stopped', '已关闭'],
  retrying: ['in-progress', '正在重试单项'],
};
const recoveryLabels = {
  recovered: ['success', '已观测指标达标'], not_recovered: ['error', '仍异常'], insufficient: ['warning', '数据不足'],
};
const live = new Set(['running', 'pausing', 'verifying']);
const formatTime = epoch => epoch ? new Date(epoch * 1000).toLocaleString('zh-CN', {hour12: false}) : '—';

function State({item}) {
  if (item.state === 'complete' && item.recovery_status) {
    const [type, label] = recoveryLabels[item.recovery_status] || [];
    if (type) return <StatusIndicator type={type}>{label}</StatusIndicator>;
  }
  if (item.state === 'complete' && item.result_id) return <StatusIndicator type="pending">待复测</StatusIndicator>;
  const [type, label] = stateLabels[item.state] || ['info', item.state || '未知'];
  return <StatusIndicator type={type}>{label}</StatusIndicator>;
}

function Evidence({rows}) {
  return <SpaceBetween size="xs">{rows.map((row, index) => <div className="evidence-row" key={row.id || index}>
    <Box fontWeight="semibold">{row.title || row.id}</Box>
    <Box color="text-body-secondary">{row.detail ||
      (row.baseline != null || row.current != null ? `${row.baseline ?? '—'} → ${row.current ?? '—'} ${row.unit || ''}` : '')}</Box>
    {(row.query || row.promql) && <code>{row.query || row.promql}</code>}
  </div>)}</SpaceBetween>;
}

function QueryBasis({basis}) {
  if (!basis || (!basis.directions.length && !basis.readings.length)) return null;
  return <ExpandableSection headerText="查看查询依据">
    <SpaceBetween size="xs">
      {basis.directions.map(direction => <div key={direction.domain}>
        <Box fontWeight="semibold">{direction.title} · {assessmentStatus[direction.status]?.[1] || '待核实'}</Box>
        {direction.support.length > 0 && <Box>异常信号 · {direction.support.join('、')}</Box>}
        {direction.counter.length > 0 && <Box>局部反证 · {direction.counter.join('、')}</Box>}
      </div>)}
      {basis.context.length > 0 && <Box>同期线索 · {basis.context.join('、')}</Box>}
      {basis.missing_samples.length > 0 && <Box>待补同窗样本量 · {basis.missing_samples.join('、')}</Box>}
      {basis.readings.map(row => <Box key={row.id} color="text-body-secondary">
        [{row.id}] {row.title || row.id} · {row.baseline ?? '—'} → {row.current ?? '—'} {row.unit}
      </Box>)}
    </SpaceBetween>
  </ExpandableSection>;
}

function AssessmentChange({change}) {
  const before = assessmentStatus[change.previous_status]?.[1];
  const after = assessmentStatus[change.status]?.[1] || '待核实';
  return <SpaceBetween size="xxs">
    <Box>{change.title} · {before && before !== after ? before + ' → ' : ''}{after}</Box>
    {change.support.length > 0 && <Box color="text-body-secondary">异常信号 · {change.support.join('、')}</Box>}
    {change.counter.length > 0 && <Box color="text-body-secondary">局部反证 · {change.counter.join('、')}</Box>}
    {change.context.length > 0 && <Box color="text-body-secondary">同期线索 · {change.context.join('、')}</Box>}
    {change.gaps.length > 0 && <Box color="text-body-secondary">
      {change.gaps.map(gap => gap.evidence + '（' + (gapStatus[gap.reason] || '待核实') + '）').join('、')}
    </Box>}
  </SpaceBetween>;
}

export const Timeline = React.memo(function Timeline({events}) {
  return <SpaceBetween size="s">{events.length ? events.map((event, index) => <div className="timeline-row"
    key={event.seq || `${event.operation}-${index}`}>
    <div className="timeline-dot" />
    <div className="timeline-content">
      <SpaceBetween size="xs">
        <div className="event-tags"><Badge color="blue">{event.role}</Badge>
          <span>{event.phase || event.operation}</span>
          {typeof event.elapsed_ms === 'number' && <span>{Math.round(event.elapsed_ms)} ms</span>}</div>
        {event.assessment?.title ? <AssessmentChange change={event.assessment}/> : <Box>{event.detail}</Box>}
        {event.query_titles?.length > 0 &&
          <Box color="text-body-secondary">{event.read_started ? '正在查' : '本轮计划'} · {event.query_titles.join('、')}</Box>}
        <QueryBasis basis={event.query_basis}/>
        {event.records?.length > 0 && <ExpandableSection headerText={`查看证据 · ${event.records.length}`}><Evidence rows={event.records} /></ExpandableSection>}
        {event.recommendations?.length > 0 && <ExpandableSection headerText="处置建议"><ul>{event.recommendations.map((line, i) => <li key={i}>{line}</li>)}</ul></ExpandableSection>}
      </SpaceBetween>
    </div>
  </div>) : <Box color="text-body-secondary">等待第一条调查记录。</Box>}</SpaceBetween>;
});

const workflowMoving = new Set(['queued', 'running', 'pausing', 'verify_queued', 'verifying', 'retry_queued', 'retrying']);
export function LiveInvestigationStatus({detail, events = detail.events || []}) {
  if (!workflowMoving.has(detail.state)) return null;
  const latest = events.at(-1);
  const flow = events.filter(event => event.flow_id === latest?.flow_id).reverse();
  const plan = flow.find(event => event.operation === 'select_ops_probes');
  const planning = latest?.operation === 'phase' && latest.phase === '证据规划';
  const query = flow.find(event => event.operation === 'phase' && event.read_started && event.round === plan?.round);
  const returned = new Set(flow.filter(event => event.round === query?.round &&
    event.operation === 'read_ops_signal').flatMap(event => (event.records || []).map(row => row.id)));
  const reading = (query?.query_titles || []).filter((_, index) => !returned.has(query.query_ids?.[index]));
  const progress = detail.verification_progress;
  const isCurrentVerification = latest?.verification_anchor != null && latest.verification_anchor === progress?.anchor;
  let status = latest?.phase || '准备取证';
  if (detail.state === 'pausing') status = '等待当前操作到达保存点';
  else if (detail.state === 'verify_queued') status = '等待复测启动';
  else if (detail.state === 'retry_queued') status = '等待单项重试启动';
  else if (detail.state === 'queued') status = '等待调查启动';
  else if (detail.state === 'verifying') {
    status = '准备读取处置后的数据';
    if (latest?.operation === 'read_ops_recovery_probe' && isCurrentVerification &&
        latest.query_titles?.length && !progress.samples.some(row => latest.query_ids?.includes(row.id))) {
      status = '正在读取 ' + latest.query_titles.join('、');
    } else if (latest?.operation === 'validate_ops_recovery' && isCurrentVerification) {
      status = latest.detail;
    } else if (latest?.operation === 'report' && latest.recovery_status) {
      status = '复测结果已生成，正在登记';
    } else if (progress?.samples.length) {
      status = progress.samples.length === progress.total ? '读数已保存，等待验收结果' : '读数已保存，准备读取下一项';
    }
  } else if (detail.state === 'retrying') {
    status = latest?.operation === 'retry_probe' ? '正在补采 ' + latest.detail : '正在处理单项补采';
  } else if (reading.length) {
    status = '正在查询 ' + reading.join('、');
  } else if (returned.size && latest?.operation === 'read_ops_signal') {
    status = '已返回本轮读数，等待复核';
  } else if (latest?.operation === 'select_ops_probes') {
    status = '已选定本轮查询，准备取证';
  }
  return <Container header={<Header variant="h2">当前步骤</Header>}>
    <SpaceBetween size="s">
      <StatusIndicator type="in-progress">{status}</StatusIndicator>
      {detail.state === 'running' && plan && !planning && <>
        <Box color="text-body-secondary">本轮查询依据 · {plan.detail}</Box>
        <QueryBasis basis={plan.query_basis}/>
      </>}
      {detail.state === 'running' && latest?.operation === 'update_ops_hypothesis' && <Box>{latest.detail}</Box>}
    </SpaceBetween>
  </Container>;
}

const windowChoices = [
  {value: '5m', label: '5 分钟'}, {value: '15m', label: '15 分钟'}, {value: '30m', label: '30 分钟'},
];

function StartForm({context, onStart, submitting, bindings, preferredBinding, services, preferredService}) {
  const [job, setJob] = useState('');
  const [question, setQuestion] = useState('');
  const [modelOverride, setModelOverride] = useState(null);
  const [selected, setSelected] = useState(preferredBinding || '');
  const [serviceId, setServiceId] = useState(preferredService || '');
  const [window, setWindow] = useState(null);
  const [policyId, setPolicyId] = useState(null);
  const [historicalAt, setHistoricalAt] = useState('');
  const binding = bindings.find(item => item.id === selected);
  const chosenService = services.find(item => item.id === serviceId);
  const service = chosenService || services.find(item => item.bindings.includes(binding?.id));
  const strategies = context.settings?.strategies || [];
  const strategy = strategies.find(item => item.id === (policyId || service?.strategy_id || context.settings?.workspace?.strategy_id));
  const modelName = strategy?.model_mode === 'rules' ? '' : strategy?.model_mode === 'connection' ?
    context.settings.models.find(item => item.id === strategy.model_id)?.name : context.model && (context.model_name || '服务器模型');
  const useModel = Boolean(modelName && (modelOverride ?? true));
  const policyChoices = [{value: null, label: '跟随服务或工作区默认策略'}, ...entryOptions(strategies)];
  const windows = [{value: null, label: '沿用默认 · ' + (strategy?.window || '5m')}, ...windowChoices];
  const serviceChoices = [{value: '', label: '直接选择监控接入'},
    ...services.map(item => ({value: item.id, label: item.name + ' · ' + item.environment, description: item.cluster || item.owner}))];
  const choices = [{value: '', label: '服务器默认 Prometheus'},
    ...bindings.map(item => ({value: item.id, label: item.name, description: item.job}))];
  const available = chosenService ? choices.filter(item => chosenService.bindings.includes(item.value)) : choices;
  const discoveredJobs = (context.jobs || []).map(item => ({label: item, value: item}));
  const historyTime = historicalAt ? new Date(historicalAt) : null;
  const usableTime = !historyTime || (Number.isFinite(historyTime.valueOf()) && historyTime.valueOf() <= Date.now());
  const hasTarget = Boolean((binding || (!selected && job.trim())) && usableTime && (!serviceId || chosenService));
  const target = {job: binding ? binding.job : job.trim(), binding_id: binding?.id, service_id: service?.id,
    question: question.trim(), strategy_id: policyId, window, at: usableTime ? historyTime?.toISOString() : undefined};
  const ready = hasTarget && Boolean(target.question);
  function submit(event) {
    event.preventDefault();
    if (!ready) return;
    onStart({...target, model: useModel});
  }
  return <Container header={<Header variant="h2">发起调查</Header>}>
    <form onSubmit={submit}>
      <SpaceBetween size="m">
        {services.length > 0 && <FormField label="服务目录">
          <Select options={serviceChoices} selectedOption={serviceChoices.find(item => item.value === serviceId) || serviceChoices[0]}
            onChange={({detail}) => {
              const id = detail.selectedOption.value;
              setServiceId(id);
              setSelected(services.find(item => item.id === id)?.primary_binding || '');
              setModelOverride(null);
            }} />
        </FormField>}
        <ColumnLayout columns={2}>
          <FormField label="监控接入">
            <Select options={available} selectedOption={available.find(item => item.value === selected) || available[0] || null}
              onChange={({detail}) => setSelected(detail.selectedOption.value)} />
          </FormField>
          <FormField label="服务范围 · Prometheus job">
            <Input value={binding ? binding.job : job} onChange={({detail}) => setJob(detail.value)}
              readOnly={Boolean(binding)} placeholder="输入要调查的服务 job" />
          </FormField>
        </ColumnLayout>
        {!selected && discoveredJobs.length > 0 && <FormField label="从默认监控发现的 job 中选择">
          <Select options={discoveredJobs} selectedOption={discoveredJobs.find(option => option.value === job) || null}
            placeholder="选择已有 job" filteringType="auto" onChange={({detail}) => setJob(detail.selectedOption.value)} />
        </FormField>}
        <FormField label="调查问题">
          <Textarea value={question} onChange={({detail}) => setQuestion(detail.value)}
            placeholder="填写故障现象、受影响的接口或告警信息" rows={3} />
        </FormField>
        {strategies.length > 0 && <FormField label="调查策略" description={strategy ?
          strategy.name + ' · 最多 ' + strategy.rounds + ' 轮，每轮 ' + strategy.batch_size + ' 项查询' : '当前使用系统默认策略。'}>
          <Select options={policyChoices} selectedOption={policyChoices.find(option => option.value === policyId) || policyChoices[0]}
            onChange={({detail}) => {setPolicyId(detail.selectedOption.value); setWindow(null); setModelOverride(null);}} />
        </FormField>}
        <ColumnLayout columns={2}>
          <FormField label="调查窗口" description={strategy?.baseline_offset ?
            '与向前偏移 ' + strategy.baseline_offset + ' 的等长基线窗口比较。' : '与相邻且不重叠的上一窗口比较。'}>
            <Select options={windows} selectedOption={windows.find(option => option.value === window) || windows[0]}
              onChange={({detail}) => setWindow(detail.selectedOption.value)} />
          </FormField>
          <FormField label="故障时间（选填）" description="留空则查询当前窗口。"
            errorText={usableTime ? undefined : '故障时间不能晚于当前。'}>
            <input aria-label="故障时间" type="datetime-local" className="date-field"
              value={historicalAt} onChange={event => setHistoricalAt(event.target.value)} />
          </FormField>
        </ColumnLayout>
        <Coverage target={target} available={hasTarget} dashboard={context.dashboard} />
        <Toggle checked={useModel} disabled={!modelName} onChange={({detail}) => setModelOverride(detail.checked)}>
          {modelName ? '使用 ' + modelName + ' 选择下一步取证' :
            strategy?.model_mode === 'rules' ? '当前策略使用规则取证' : '当前使用规则取证 · 模型未配置'}
        </Toggle>
        <Button variant="primary" formAction="submit" loading={submitting} disabled={!ready}>开始调查</Button>
      </SpaceBetween>
    </form>
  </Container>;
}

export function LocalEvents({context, onConnection, onAgent, agent, preferredBinding, preferredService, selected, onEvent}) {
  const [rows, setRows] = useState([]);
  const [detail, setDetail] = useState(null);
  const [error, setError] = useState('');
  const [refreshWarning, setRefreshWarning] = useState('');
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState('');
  const [changed, setChanged] = useState('');
  const revision = useRef(0);
  const [bindings, setBindings] = useState([]);
  const [services, setServices] = useState([]);
  const [detailTab, setDetailTab] = useState('investigation');

  useEffect(() => {
    api('/api/opsdesk/bindings').then(setBindings).catch(e => setError(e.message));
    api('/api/opsdesk/services').then(data => setServices(data.services)).catch(e => setError(e.message));
  }, []);

  useEffect(() => {
    setDetail(null);
    setError('');
    setRefreshWarning('');
    setNote('');
    setChanged('');
    setDetailTab('investigation');
  }, [selected]);

  useEffect(() => {
    const controller = new AbortController();
    let loading = false;
    async function refresh() {
      if (loading) return;
      loading = true;
      const request = revision.current;
      try {
        const data = await api('/api/opsdesk/incidents' + (selected ? '/' + selected : ''), {signal: controller.signal});
        if (!controller.signal.aborted && request === revision.current) {
          if (selected) setDetail(data);
          else setRows(data);
          setRefreshWarning('');
        }
      } catch (e) {
        if (!controller.signal.aborted && request === revision.current) {
          if (isTemporaryConnectionError(e)) setRefreshWarning('连接暂时中断，正在重试。页面保留最近取得的证据。');
          else {
            setDetail(null);
            setRows([]);
            setRefreshWarning(e.message);
          }
        }
      } finally {
        loading = false;
      }
    }
    refresh();
    const timer = setInterval(refresh, (context.settings?.workspace?.refresh_seconds || 2) * 1000);
    return () => {controller.abort(); clearInterval(timer);};
  }, [selected, context.settings?.workspace?.refresh_seconds]);

  async function start(body) {
    setBusy(true);
    setError('');
    try {
      onEvent((await api('/api/opsdesk/incidents', {body})).id);
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  async function action(name, evidenceId) {
    setBusy(true);
    setError('');
    revision.current += 1;
    try {
      const path = `/api/opsdesk/incidents/${selected}`;
      await api(`${path}/actions`, {
        body: {action: name, ...(evidenceId ? {evidence_id: evidenceId} : {}),
          ...(name === 'note' ? {note, changed_at: changed ? new Date(changed).toISOString() : null} : {})},
      });
      const updated = await api(path);
      revision.current += 1;
      setDetail(current => current?.id === updated.id ? updated : current);
      if (name === 'note') {
        setNote('');
        setChanged('');
      }
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  const banner = error ? <Alert type="error" dismissible onDismiss={() => setError('')}>{error}</Alert> :
    refreshWarning && <Alert type="warning">{refreshWarning}</Alert>;
  if (!selected && agent) return <SpaceBetween size="l">
    <Header variant="h1" description="选择服务，用自然语言发起调查。证据和处置建议会保存在事件中。"
      actions={<Button onClick={onConnection}>管理监控接入</Button>}>故障排查智能体</Header>
    {banner}
    <StartForm context={context} bindings={bindings} onStart={start} submitting={busy}
      preferredBinding={preferredBinding} services={services} preferredService={preferredService} />
    <Container header={<Header variant="h2">调查完成后</Header>}>
      <Box color="text-body-secondary">打开事件看取证和判断依据。完成处置后记录时间，再对照原窗口复测。</Box>
    </Container>
  </SpaceBetween>;
  if (!selected) return <SpaceBetween size="l">
    <Header variant="h1" description="跟进实时告警、调查记录和恢复复测。"
      actions={<SpaceBetween direction="horizontal" size="s">
        <Button onClick={onConnection}>监控接入</Button>
        <Button variant="primary" onClick={onAgent}>发起调查</Button>
      </SpaceBetween>}>事件工作台</Header>
    {banner}
    <Table header={<Header counter={`(${rows.length})`}>事件</Header>} items={rows} stickyHeader
      columnDefinitions={[
        {id: 'title', header: '事件', cell: item => <Link href={'#events/' + item.id}>{item.title}</Link>},
        {id: 'job', header: '服务范围', cell: item => item.service ? item.service.name + ' · ' + item.service.environment : item.job},
        {id: 'state', header: '状态', cell: item => <State item={item} />},
        {id: 'source', header: '来源', cell: item => item.source},
        {id: 'created', header: '收到时间', cell: item => formatTime(item.created)},
      ]} empty={<Box textAlign="center" padding="l">暂无事件。监控告警送达后会出现在这里。</Box>} />
  </SpaceBetween>;

  const current = detail?.state;
  const recovery = recoveryLabels[detail?.recovery_status];
  const hasResult = Boolean(detail?.result_id);
  const service = detail?.service;
  const intake = detail?.intake;
  const intakeCoverage = detail?.intake_coverage;
  const resumingVerification = detail?.resume_work === 'verify';
  const recoveryReady = detail?.verify_available_at != null && detail.verify_available_at * 1000 <= Date.now();
  const canVerify = hasResult && recoveryReady && !resumingVerification && ['complete', 'human', 'failed'].includes(current);
  const canClose = service && current === 'complete' && detail.changed_at && detail.recovery_status === 'recovered';
  const canRetryEvidence = service && !resumingVerification && ['complete', 'human', 'paused', 'failed'].includes(current);
  const timeValid = !changed || Number.isFinite(+new Date(changed)) && +new Date(changed) <= Date.now();
  const canSaveTime = ['complete', 'human', 'paused', 'failed'].includes(current);
  const eventScope = detail && [detail.source, service?.name || detail.job, service?.environment, service?.cluster,
    formatTime(detail.created)].filter(Boolean).join(' · ');
  const investigation = detail && <SpaceBetween size="l">
    {intake && <Container header={<Header variant="h2">告警接收与取证范围</Header>}>
      <SpaceBetween size="m">
        <ColumnLayout columns={3} variant="text-grid">
          <div><Box fontWeight="bold">告警来源</Box><Box>{intake.receiver}</Box>
            <Box color="text-body-secondary">{Object.entries(intake.matched_labels).map(([key, value]) => key + '=' + value).join(' · ')}</Box></div>
          <div><Box fontWeight="bold">服务归属</Box>
            <Box>{service ? service.name + ' · ' + service.environment : '尚未绑定服务'}</Box>
            <Box color="text-body-secondary">告警开始 {formatTime(intake.started_at)}</Box></div>
          <div><Box fontWeight="bold">调查接入</Box><Box>{intake.metric_binding || '待登记服务'}</Box>
            {service && <Box color="text-body-secondary">目标 job {detail.job}</Box>}</div>
        </ColumnLayout>
        {intakeCoverage && <ColumnLayout columns={2} variant="text-grid">
          <div><Box fontWeight="bold">Prometheus 实测</Box><Box>{intakeCoverage.address}</Box>
            <Box>{intakeCoverage.signal.detail || (intakeCoverage.signal.metric + ' · 调查窗 ' +
              intakeCoverage.signal.series + ' 条序列 · 基线窗 ' + intakeCoverage.signal.baseline_series + ' 条序列')}</Box>
            <Box color="text-body-secondary">实际查询标签 {Object.entries(intakeCoverage.labels)
              .map(([key, value]) => key + '=' + value).join(' · ')}</Box></div>
          <div><Box fontWeight="bold">查询窗口</Box>
            <Box>调查窗 {intakeCoverage.current.map(formatTime).join(' — ')}</Box>
            <Box>基线窗 {intakeCoverage.baseline.map(formatTime).join(' — ')}</Box>
            <Box color="text-body-secondary">最近可见样本 {formatTime(intakeCoverage.signal.last_sample)} · 取证于 {formatTime(intakeCoverage.checked_at)}</Box></div>
        </ColumnLayout>}
      </SpaceBetween>
    </Container>}
    <Container header={<Header variant="h2">调查控制</Header>}><SpaceBetween size="m">
      {detail.message && <Alert type="warning">{detail.message}</Alert>}
      {intake?.match === 'unassigned' && <Alert type="warning" action={<Button onClick={onConnection}>核对监控接入</Button>}>
        该告警当时未匹配到已登记服务。绑定服务后，可从服务目录对同一时间段发起调查。
      </Alert>}
      {current === 'pausing' && <Alert type="info">当前只读查询结束后将在保存点暂停。</Alert>}
      {current === 'human' && <Alert type="info">你已接管，可以记录处置并发起只读复测。</Alert>}
      {recovery && <StatusIndicator type={recovery[0]}>{recovery[1]}</StatusIndicator>}
      {detail.alert_status === 'resolved' && <StatusIndicator type="info">{detail.source} 已报告恢复</StatusIndicator>}
      <SpaceBetween size="xs" direction="horizontal">
        {['running', 'verifying'].includes(current) && <Button loading={busy} onClick={() => action('pause')}>暂停</Button>}
        {['running', 'verifying', 'pausing', 'paused', 'failed', 'complete'].includes(current) &&
          <Button loading={busy} onClick={() => action('takeover')}>人工接管</Button>}
        {intake?.match !== 'unassigned' && ['paused', 'failed', 'queued', 'human'].includes(current) &&
          <Button variant="primary" loading={busy} onClick={() => action('resume')}>
            {resumingVerification ? '继续复测' : current === 'human' ? '交还 Agent' :
              current === 'queued' ? '开始调查' : '继续调查'}
          </Button>}
        {hasResult && <Button onClick={() => setDetailTab('recovery')}>前往处置与复测</Button>}
      </SpaceBetween>
      {live.has(current) && <Box color="text-body-secondary">最近更新 {formatTime(detail.updated)}</Box>}
    </SpaceBetween></Container>
    <LiveInvestigationStatus detail={detail} />
    <Container header={<Header variant="h2" actions={<State item={detail} />}>实时调查记录</Header>}>
      <Timeline events={detail.events.filter(event => event.operation !== 'read_ops_recovery')} />
    </Container>
  </SpaceBetween>;
  const disposition = detail && <SpaceBetween size="l">
    <Container header={<Header variant="h2" actions={<SpaceBetween direction="horizontal" size="s">
      {canVerify && <Button variant="primary" loading={busy} onClick={() => action('verify')}>复测恢复</Button>}
      {detail.can_retry_verification && <Button loading={busy} onClick={() => action('retry_verification')}>补采本轮缺测指标</Button>}
      {canClose && <Button loading={busy} onClick={() => action('close')}>确认关闭</Button>}
    </SpaceBetween>}>现场补充与处置记录</Header>}><SpaceBetween size="m">
      {detail.message && <Alert type="warning">{detail.message}</Alert>}
      {detail.notes.map((item, i) => <div className="note" key={i}><span>{formatTime(item.at)}</span><div>{item.text}</div></div>)}
      {detail.changed_at && <Box color="text-body-secondary">已记录处置完成时间 {formatTime(detail.changed_at)}</Box>}
      {hasResult && !service && <Alert type="info" action={<Button onClick={onConnection}>打开监控接入</Button>}>
        请先登记服务或主机及其恢复标准，再发起具有完整验收条件的调查。
      </Alert>}
      {service && hasResult && !detail.changed_at && <Box>填写并保存处置完成时间后才能发起复测。</Box>}
      {detail.verify_available_at && !recoveryReady && <StatusIndicator type="pending">
        等待处置后完整窗口，可在 {formatTime(detail.verify_available_at)} 后复测
      </StatusIndicator>}
      {resumingVerification && ['paused', 'human', 'failed'].includes(current) &&
        <Button variant="primary" loading={busy} onClick={() => action('resume')}>继续复测</Button>}
      {current !== 'closed' && <>
        <FormField label="补充或处置动作">
          <Textarea rows={2} value={note} onChange={({detail: item}) => setNote(item.value)} />
        </FormField>
        <FormField label="处置完成时间（用于复测）"
          description={!canSaveTime ? '暂停当前步骤后可设置完成时间。' : undefined}
          errorText={timeValid ? undefined : '完成时间不能晚于当前。'}>
          <input className="date-field" aria-label="处置完成时间" type="datetime-local" step="1"
            value={changed} disabled={!canSaveTime} onChange={event => setChanged(event.target.value)} />
        </FormField>
        <Button disabled={!note.trim() || !timeValid || current === 'retrying'} loading={busy} onClick={() => action('note')}>保存记录</Button>
      </>}
    </SpaceBetween></Container>
    <IncidentRecovery detail={detail} dashboard={context.dashboard} />
  </SpaceBetween>;
  return <SpaceBetween size="l">
    <Header variant="h1" description={eventScope}
      actions={<Button onClick={() => onEvent()}>返回事件</Button>}>{detail?.id === selected ? detail.title : '事件详情'}</Header>
    {banner}
    {detail?.id === selected ? <SpaceBetween size="l">
      <State item={detail} />
      <IncidentSummary detail={detail} scope={service ? [service.name, service.environment, service.cluster].filter(Boolean).join(' · ') : detail.job}
        onEvidence={() => setDetailTab('evidence')} onRecovery={() => setDetailTab('recovery')} />
      <Tabs activeTabId={detailTab} onChange={({detail: item}) => setDetailTab(item.activeTabId)} tabs={[
        {id: 'investigation', label: '调查', content: investigation},
        {id: 'evidence', label: '证据', content: <SpaceBetween size="l">
          <IncidentEvidence detail={detail} dashboard={context.dashboard} onRecovery={() => setDetailTab('recovery')}
            retryBusy={busy} onRetry={canRetryEvidence ? id => action('retry_probe', id) : undefined} />
          {detail.investigation?.runbooks?.length > 0 && <Container
            header={<Header variant="h2" description="作为排查参考。现场结论以监控证据为准。">调查引用的手册</Header>}>
            <RunbookResults matches={detail.investigation.runbooks} />
          </Container>}
        </SpaceBetween>},
        {id: 'recovery', label: '处置与复测', content: disposition},
        {id: 'handoff', label: '交接', content: <IncidentHandoff detail={detail} onRecovery={() => setDetailTab('recovery')} />},
      ]} />
    </SpaceBetween> : !refreshWarning && !error && <StatusIndicator type="loading">正在读取事件</StatusIndicator>}
  </SpaceBetween>;
}
