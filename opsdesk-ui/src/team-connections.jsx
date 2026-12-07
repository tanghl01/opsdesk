import React, {useEffect, useRef, useState} from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Container from '@cloudscape-design/components/container';
import CopyToClipboard from '@cloudscape-design/components/copy-to-clipboard';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import FormField from '@cloudscape-design/components/form-field';
import Header from '@cloudscape-design/components/header';
import Link from '@cloudscape-design/components/link';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Table from '@cloudscape-design/components/table';
import Textarea from '@cloudscape-design/components/textarea';
import Coverage from './coverage';
import TeamEnrollment from './team-enrollment';
import {reasonCounts, routeReason} from './team-alert-labels';
import {isTemporaryConnectionError} from './http';

const providerNames = {prometheus: 'Prometheus 兼容接口', zabbix: 'Zabbix', cloudwatch: 'AWS CloudWatch'};
const when = value => new Date(value * 1000).toLocaleString('zh-CN', {hour12: false});
const statuses = {
  matched: ['success', '唯一归属'],
  unmatched: ['warning', '未匹配服务'],
  ambiguous: ['warning', '多服务匹配'],
  scope_missing: ['warning', '缺少范围标签'],
  scope_conflict: ['error', '范围标签冲突'],
  invalid: ['error', '状态或开始时间无效'],
  test: ['info', '平台测试通知'],
};
const accessFailures = {
  denied: '数据源拒绝当前只读凭据',
  timeout: '读取超时，检查网络和数据源',
  unavailable: '数据源读取失败',
  not_configured: '检查目标地址或数据源配置',
  empty: '查询已返回，窗口内没有目标序列',
  missing: '窗口内缺少必验指标',
};
const coverageSourceIssues = {
  source_changed: '指标目标的地址、租户或查询范围已变化。请用新窗口检查当前配置。',
  missing_provenance: '上次检查缺少可核对的指标来源。请用新窗口重新检查。',
};

function RoutePreview({receiver, service, teamRequest, onMatch}) {
  const [envelope, setEnvelope] = useState('');
  const [view, setView] = useState({busy: false, error: '', rows: []});
  const request = useRef(null);
  useEffect(() => () => request.current?.abort(), []);
  const path = '/api/team/receivers/' + encodeURIComponent(receiver.id);
  async function preview() {
    const controller = new AbortController();
    request.current = controller;
    setView({busy: true, error: '', rows: []});
    try {
      const data = await teamRequest(path + '/preview', {body: {envelope}, signal: controller.signal});
      if (!controller.signal.aborted) {
        setView({busy: false, error: '', rows: data.alerts, truncated: data.truncated});
        const matched = service && !data.truncated && data.alerts.length > 0 && data.alerts.every(row => row.service?.id === service.id &&
          (row.status === 'matched' || row.test_route === 'matched'));
        onMatch?.(matched);
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        setView({busy: false, error: error.message, rows: []});
        onMatch?.(false);
      }
    }
  }
  return <SpaceBetween size="m">
    {receiver.routes?.length > 0 && <Table items={receiver.routes} variant="embedded" columnDefinitions={[
      {id: 'labels', header: '告警匹配标签', cell: route =>
        Object.entries(route.labels).map(([name, value]) => name + '=' + value).join(' · ')},
      {id: 'state', header: '目录匹配结果', cell: route => <StatusIndicator type={route.state === 'matched' ? 'success' : 'warning'}>
        {routeReason(route.state)}
      </StatusIndicator>},
      {id: 'sample', header: '加载预览样例', cell: route => route.preview_sample ?
        <Button disabled={view.busy} onClick={() => {
          setEnvelope(route.preview_sample); setView({busy: false, error: '', rows: []}); onMatch?.(false);
        }}>使用样例</Button> : '粘贴平台报文'},
    ]}/>}
    <FormField label="Webhook JSON" description={receiver.format === 'template'
      ? '粘贴按平台通知模板生成的 JSON。预览只计算归属。'
      : '粘贴监控平台的报文。预览只计算归属。'}>
      <Textarea rows={5} value={envelope} readOnly={view.busy} onChange={({detail}) => {
        setEnvelope(detail.value);
        setView({busy: false, error: '', rows: []});
        onMatch?.(false);
      }} />
    </FormField>
    <Button onClick={preview} loading={view.busy} disabled={!envelope.trim() || envelope.length > 256_000}>预览告警归属</Button>
    {view.error && <Alert type="error">{view.error}</Alert>}
    {view.truncated > 0 && <Alert type="warning">预览覆盖报文中的告警。发送端另有 {view.truncated} 条未包含。</Alert>}
    {view.rows.length > 0 && <Table items={view.rows} trackBy="index" columnDefinitions={[
      {id: 'index', header: '报文序号', cell: row => row.index},
      {id: 'status', header: '归属结果', cell: row => {
        const [type, label] = statuses[row.status];
        return <StatusIndicator type={type}>{label}</StatusIndicator>;
      }},
      {id: 'service', header: '目标服务', cell: row => row.service?.id ||
        (row.status === 'matched' || row.test_route === 'matched' ? '当前账号无权查看' : '—')},
      {id: 'action', header: '新告警接收后', cell: row => row.would_queue ? '排队调查' :
        row.status === 'matched' && row.phase === 'resolved' ? '记录告警恢复状态' :
          row.status === 'test' ? routeReason(row.test_route) + ' · 仅记录投递结果' :
            row.status === 'invalid' ? '跳过' : '等待人工处理'},
    ]} />}
    {service && view.rows.length > 0 && view.rows.some(row => row.service?.id !== service.id) &&
      <Alert type="warning">这批报文中有告警未归属到所选服务。请按上方结果核对标签和环境。</Alert>}
  </SpaceBetween>;
}

function StepStatus({title, type, status}) {
  return <div><Box fontWeight="bold">{title}</Box><StatusIndicator type={type}>{status}</StatusIndicator></div>;
}

const watchOutcomes = {
  waiting: ['等待测试通知', '从监控平台的测试入口或独立测试联系人发一条测试通知。若这里没有变化，查看平台的投递日志和代理转发。'],
  matched: ['测试已送达并匹配本服务', '可用正式接收地址接入正式告警。'],
  auth_rejected: ['接收器拒绝凭据', '核对发送端的 Authorization Bearer 令牌是否属于当前接收器，再重发这次测试。'],
  auth_unconfigured: ['接收器缺少令牌', '请部署管理员补齐此接收器的令牌配置，再重发测试。'],
  body_too_large: ['测试报文超过 256 KB', '缩小平台的告警分组，只发送本服务的测试通知。'],
  invalid_json: ['无法读取测试 JSON', '核对发送端 Content-Type 和请求体，确保发送一个 JSON 对象。'],
  invalid_envelope: ['报文与接收器格式不符', '打开告警归属预览，按原生格式或已配置的字段映射核对告警列表。'],
  source_truncated: ['发送端截断了本批告警', '缩小平台分组后再发送测试，保证所选服务的测试通知完整。'],
  test_marker_missing: ['报文缺少测试标记', '在本次测试通知上添加 opsdesk_test=true，或使用接收器配置的测试字段。'],
  unmatched: ['告警标签未命中规则', '用平台实际发送的 JSON 做归属预览，核对服务名与路由要求的标签。'],
  ambiguous: ['告警命中了多个服务', '请维护者为当前服务增加可区分的路由标签，再重发测试。'],
  scope_missing: ['报文缺少环境或其他范围标签', '对照归属预览中的要求补齐标签，再用同一个测试地址投递。'],
  scope_conflict: ['报文的范围标签冲突', '核对环境、集群和命名空间是否与服务目录一致。'],
  other_service: ['通知匹配到其他服务', '核对发送端选择的服务以及环境标签，再重新发送。'],
};
const routingFailures = ['invalid_envelope', 'unmatched', 'ambiguous', 'scope_missing', 'scope_conflict', 'other_service'];

function IntakeDeliveryWatch({serviceId, receiver, teamRequest, refresh, onReviewRouting}) {
  const [created, setCreated] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const observed = receiver.intake_watch;
  const watch = created && (!observed || created.started_at > observed.started_at) ? created : observed;
  const routingChanged = watch?.invalidated_reason === 'routing_changed';
  const active = watch?.id && watch.active !== false && watch.expires_at * 1000 > Date.now();
  const [title, guidance] = watchOutcomes[active ? watch.status : 'waiting'] || watchOutcomes.waiting;
  const attempts = watch?.attempts || [];
  const address = new URL(receiver.url, location.origin);
  if (active) address.searchParams.set('intake_watch', watch.id);

  async function begin() {
    setBusy(true);
    setError('');
    try {
      const result = await teamRequest('/api/team/intake-watch', {body: {service: serviceId, receiver: receiver.id}});
      setCreated(result);
      refresh();
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
    }
  }

  return <SpaceBetween size="m">
    <Header variant="h3" actions={<SpaceBetween direction="horizontal" size="xs">
      {active && <Button onClick={refresh}>刷新结果</Button>}
      <Button onClick={begin} loading={busy}>{active ? '重新开始测试' : '开始测试投递'}</Button>
    </SpaceBetween>}>定向测试投递</Header>
    {error && <Alert type="error">{error}</Alert>}
    {active ? <>
      <FormField label="临时测试地址" description={'有效至 ' + when(watch.expires_at) + '。使用正式接收器的 Bearer 凭据。'}>
        <CopyToClipboard variant="inline" textToCopy={address.href} copyButtonAriaLabel="复制临时测试地址"
          copySuccessText="已复制测试地址" copyErrorText="复制失败，请手动选择地址" wrapText />
      </FormField>
      <Alert type={watch.status === 'matched' ? 'success' : watch.status === 'waiting' ? 'info' : 'warning'} header={title}>
        <Box>{guidance}</Box>
        {watch.last_seen_at != null && <Box color="text-body-secondary">最近一次尝试 {when(watch.last_seen_at)}</Box>}
      </Alert>
    </> : watch ? <Alert type={routingChanged ? 'warning' : 'info'}
      header={routingChanged ? '路由已更新，本次测试地址已失效' : '本次测试地址已到期'}>
      {routingChanged ? '请按当前服务标签核对归属，再生成新的测试地址。以下回执来自上一次配置。' :
        <>{watch.last_seen_at == null ? '到期前未收到测试通知。' :
          '最后一次投递结果为「' + (watchOutcomes[watch.status]?.[0] || '待核实') + '」。'}
          需要重发时，先生成新的测试地址。</>}
    </Alert> : <Box color="text-body-secondary">生成测试地址后，在独立的测试联系人或测试规则中使用。使用待验证服务的实际路由标签和测试标记。</Box>}
    {watch && (routingChanged || routingFailures.includes(watch.status)) &&
      <Button onClick={onReviewRouting}>去核对告警归属</Button>}
    {attempts.length > 0 && <Table items={attempts} variant="embedded"
      header={<Header variant="h3">本次测试的最近回执</Header>}
      columnDefinitions={[
        {id: 'at', header: '到达时间', cell: item => when(item.at)},
        {id: 'status', header: '处理结果', cell: item => <StatusIndicator type={item.status === 'matched' ? 'success' : 'warning'}>
          {watchOutcomes[item.status]?.[0] || '待核实'}
        </StatusIndicator>},
        {id: 'matched', header: '匹配本服务', cell: item => item.matched ? item.matched + ' 条' : '—'},
      ]}/>}
  </SpaceBetween>;
}

const labelIssues = {missing: '缺少', invalid: '无效', different: '与规则不符'};

function DeliveryReview({review, onEvents, onReviewRouting}) {
  if (!review || (!review.rejection && !review.pending.length)) return null;
  return <SpaceBetween size="m">
    {review.rejection && <Alert type="warning" header="最近一次报文拒绝"
      action={<Button onClick={onReviewRouting}>核对报文格式</Button>}>
      {when(review.rejection.at)} · {routeReason(review.rejection.reason)}。核对发送端模板、格式和批量大小。
    </Alert>}
    {review.pending.length > 0 && <Table items={review.pending} trackBy="id" variant="embedded"
      header={<Header variant="h3" description="这是当前接收器最近 5 条待归属通知。标签检查以所选服务的规则为准。">
        已送达，待确认归属
      </Header>}
      columnDefinitions={[
        {id: 'title', header: '告警', cell: row => <SpaceBetween size="xxs">
          <Box fontWeight="bold">{row.title}</Box><Box color="text-body-secondary">{when(row.received_at)}</Box>
        </SpaceBetween>},
        {id: 'routing', header: '路由检查', cell: row => <SpaceBetween size="xxs">
          <StatusIndicator type="warning">接收时 · {routeReason(row.original_status)}</StatusIndicator>
          {!row.current_status ? <Box>规则新增标签时，重发同一条正式通知可在原事件重新核对。</Box> :
            row.current_status === 'matched' ? <StatusIndicator type="success">当前规则已匹配到所选服务</StatusIndicator> :
            row.current_status === 'other_service' ? <Box>当前规则指向其他服务</Box> :
              row.label_issues.length > 0 ? <Box>{row.label_issues.map(issue =>
                issue.label + '（' + labelIssues[issue.state] + '）').join('、')}</Box> : null}
        </SpaceBetween>},
        {id: 'action', header: '处理', cell: row => <Button variant="inline-link" onClick={() => onEvents(row.id)}>
          {row.can_assign_here ? '打开并确认归属' : '查看待归属告警'}
        </Button>},
      ]}/>}
  </SpaceBetween>;
}

function IntakeFlow({service, teamRequest, dashboard, onEvents, version, onboarding, onBindOnboarding, onboardingBusy,
  preferredReceiver, onReceiver, resumeRequest, onResumeOpened}) {
  const [readiness, setReadiness] = useState(null);
  const [error, setError] = useState('');
  const [previewRevision, setPreviewRevision] = useState(null);
  const [coverage, setCoverage] = useState(null);
  const [checkStatus, setCheckStatus] = useState('');
  const [readinessVersion, setReadinessVersion] = useState(0);
  const routingCard = useRef(null);
  const deliveryCard = useRef(null);
  const coverageCard = useRef(null);
  const bindingRevision = onboarding && [onboarding.id, onboarding.scope, onboarding.receiver,
    onboarding.binding_current, onboarding.finished_at].join('|');
  useEffect(() => {
    const controller = new AbortController();
    let checking = false;
    async function refresh() {
      if (checking || controller.signal.aborted || document.visibilityState !== 'visible') return;
      checking = true;
      try {
        const result = await teamRequest('/api/team/intake-readiness?service=' + encodeURIComponent(service.id),
          {signal: controller.signal});
        if (!controller.signal.aborted) {setReadiness(result); setError('');}
      } catch (failure) {
        if (!controller.signal.aborted) {
          if (!isTemporaryConnectionError(failure)) setReadiness(null);
          setError(failure.message);
        }
      } finally {checking = false;}
    }
    refresh();
    const timer = setInterval(refresh, 5000);
    document.addEventListener('visibilitychange', refresh);
    return () => {
      controller.abort(); clearInterval(timer); document.removeEventListener('visibilitychange', refresh);
    };
  }, [service.id, teamRequest, version, readinessVersion, bindingRevision]);

  const receivers = readiness?.delivery.receivers || [];
  const receiver = receivers.find(item => item.id === preferredReceiver) || receivers[0];
  const activeAlert = receiver?.latest_active_event;
  const selectedAlert = activeAlert?.id || receiver?.latest_event;
  const receiverKey = receiver && receiver.id + ':' + receiver.revision;
  const hasReadiness = Boolean(readiness);
  useEffect(() => {
    if (hasReadiness && resumeRequest?.scope === service.id) {
      const card = {routing: routingCard, delivery: deliveryCard, coverage: coverageCard}[resumeRequest.step];
      if (card?.current) {
        card.current.scrollIntoView({block: 'start'});
        onResumeOpened(current => current === resumeRequest ? null : current);
      }
    }
  }, [hasReadiness, service.id, receiverKey, resumeRequest, onResumeOpened]);
  const canBind = onboarding?.id && !onboarding.finished_at && readiness?.can_operate && receiver &&
    (!onboarding.binding_current || onboarding.scope !== service.id || onboarding.receiver !== receiver.id);
  const option = item => ({value: item.id, label: item.provider_name + ' · ' + item.id});
  const saved = readiness?.coverage;
  const recent = coverage?.intake_revision === readiness?.intake_revision &&
    coverage?.coverage_attempt === readiness?.coverage_attempt &&
    coverage?.coverage_source_revision === readiness?.coverage_source_revision &&
    coverage?.checked_at >= (saved?.checked_at ?? 0) ? coverage : saved;
  const current = readiness?.can_operate ? recent : null;
  const coverageIssue = !current && coverageSourceIssues[readiness?.coverage_source_issue];
  const received = Math.max(receiver?.last_live_at || 0, receiver?.last_test_at || 0);
  const intakeWatch = receiver?.intake_watch;
  const failedTest = intakeWatch && !intakeWatch.invalidated_reason && intakeWatch.last_seen_at > received &&
    !['waiting', 'matched'].includes(intakeWatch.status);
  const pendingDelivery = receiver?.delivery_review?.pending.length > 0;
  const rejectedDelivery = receiver?.delivery_review?.rejection;
  const reviewRouting = () => routingCard.current?.scrollIntoView({block: 'start'});
  const failedRoutingTest = failedTest && routingFailures.includes(intakeWatch.status);
  const routeReady = (receiverKey && previewRevision === receiverKey) || (received && !failedRoutingTest);
  const metricsReady = current && (current.signal?.state === 'ready' ||
    current.metrics.some(row => row.baseline != null && row.current != null));
  const recovery = current?.recovery_coverage;
  const recoveryReady = recovery?.total > 0 && recovery.ready === recovery.total;
  const readState = current?.signal?.state;
  const canRetryFailed = current?.metric_routes && (readState !== 'ready' ||
    current.metric_targets?.some(row => row.signal.state !== 'ready') ||
    current.metrics.some(row => !['ready', 'low_samples'].includes(row.state)) ||
    current.sources.some(row => !['ready', 'empty'].includes(row.state)));
  const liveReady = !error && !failedTest && !['checking', 'failed'].includes(checkStatus) &&
    receiver?.credential_configured && receiver?.last_live_at &&
    metricsReady && recoveryReady;
  let deliveryStatus = ['pending', '待平台投递'];
  if (receiver && !receiver.credential_configured) deliveryStatus = ['warning', '接收凭据未配置'];
  else if (failedTest) deliveryStatus = ['warning', watchOutcomes[intakeWatch.status]?.[0] || '测试校验未通过'];
  else if (receiver?.last_live_at) deliveryStatus = ['success', '正式告警已匹配'];
  else if (receiver?.last_test_at) deliveryStatus = ['success', '测试投递已匹配'];
  else if (pendingDelivery) deliveryStatus = ['warning', '接收器有待归属告警'];
  else if (rejectedDelivery) deliveryStatus = ['warning', '接收器曾拒绝报文'];
  return <SpaceBetween size="l">
    {error && <Alert type="error">{error}</Alert>}
    <Container header={<Header variant="h2" description={service.id}>{service.name}</Header>}>
      <ColumnLayout columns={4} variant="text-grid">
        <StepStatus title="服务归属" type={routeReady ? 'success' : failedRoutingTest ? 'warning' : 'pending'}
          status={routeReady ? '已核对' : failedRoutingTest ? '请核对路由标签' : '待预览或投递'} />
        <StepStatus title="告警投递" type={deliveryStatus[0]} status={deliveryStatus[1]} />
        <StepStatus title="只读取证" type={metricsReady ? 'success' : current || coverageIssue || readiness && !readiness.can_operate ? 'warning' : 'pending'}
          status={metricsReady ? '现场数据可读' : readiness && !readiness.can_operate ? '当前账号无调查权限' :
            current ? accessFailures[readState] || '未取得可比数据' : coverageIssue ? '需重新检查来源' : '待检查数据'} />
        <StepStatus title="复测条件" type={recoveryReady ? 'success' : recovery ? 'warning' : 'pending'}
          status={recovery ? `${recovery.ready}/${recovery.total} 项必验指标可比` : '待检查样本'} />
      </ColumnLayout>
    </Container>
    <div ref={routingCard}><Container header={<Header variant="h2">核对告警归属</Header>}>
      {receiver ? <SpaceBetween size="m">
        <FormField label="接收器"><Select options={receivers.map(option)} selectedOption={option(receiver)}
          onChange={({detail}) => {onReceiver(detail.selectedOption.value); setPreviewRevision(null);}} /></FormField>
        {canBind && <Button loading={onboardingBusy}
          onClick={() => onBindOnboarding({action: 'bind', attempt: onboarding.id, service: service.id, receiver: receiver.id})}>
          将此服务和接收器用于本轮接入</Button>}
        <RoutePreview key={receiverKey} receiver={receiver} service={service} teamRequest={teamRequest}
          onMatch={matched => setPreviewRevision(matched ? receiverKey : null)} />
      </SpaceBetween> : <Box color="text-body-secondary">
        {readiness?.delivery.state === 'restricted' ? '请由接收器审核组核对投递和匹配规则。' :
          readiness ? '该服务尚未绑定接收器。请在团队部署的服务目录添加路由后刷新。' : '正在读取告警路由…'}
      </Box>}
    </Container></div>
    {receiver && <div ref={deliveryCard}><Container header={<Header variant="h2" description={receiver.provider_name}>从监控平台投递告警</Header>}>
      <SpaceBetween size="m">
        <FormField label="正式接收地址" description="在监控平台或转发器配置 Bearer 认证。">
          <CopyToClipboard variant="inline" textToCopy={new URL(receiver.url, location.origin).href}
            copyButtonAriaLabel="复制接收地址" copySuccessText="已复制接收地址" copyErrorText="复制失败，请手动选择地址" wrapText />
        </FormField>
        {!receiver.credential_configured && <Alert type="warning">接收器凭据尚未配置。请检查团队部署中的接收令牌。</Alert>}
        {!receiver.auto_investigate && <Alert type="info">此接收器当前由值班人手动发起调查。</Alert>}
        <Box fontWeight="bold">{receiver.guide.step}</Box>
        <Box>{receiver.guide.detail} {receiver.guide.docs && <Link href={receiver.guide.docs} external>平台文档</Link>}</Box>
        {received ? <ColumnLayout columns={2} variant="text-grid">
          <div><Box fontWeight="bold">最近测试投递</Box><Box>{receiver.last_test_at ? when(receiver.last_test_at) : '尚未投递'}</Box></div>
          <div><Box fontWeight="bold">最近匹配的正式投递</Box><Box>{receiver.last_live_at ? when(receiver.last_live_at) : '尚未收到'}</Box></div>
        </ColumnLayout> : !pendingDelivery && !rejectedDelivery && !failedTest &&
          <StatusIndicator type="pending">等待监控平台投递。页面每 5 秒核对一次投递结果。</StatusIndicator>}
        {receiver.last_test_at && !receiver.last_live_at && !failedTest &&
          <Alert type="info">测试已匹配所选服务。发送一条正式告警即可检验自动调查。</Alert>}
        {selectedAlert && <SpaceBetween size="xs">
          {activeAlert && <Box color="text-body-secondary">最新待处理告警触发于 {when(activeAlert.started_at)}</Box>}
          <Button onClick={() => onEvents(selectedAlert)}>
            {activeAlert ? '打开最新待处理告警' : '查看最近投递关联的事件'}
          </Button>
        </SpaceBetween>}
        <DeliveryReview review={receiver.delivery_review} onEvents={onEvents} onReviewRouting={reviewRouting} />
        {readiness?.can_operate && <IntakeDeliveryWatch key={receiver.id + ':' + receiver.revision}
          serviceId={service.id} receiver={receiver} teamRequest={teamRequest} refresh={() => setReadinessVersion(value => value + 1)}
          onReviewRouting={reviewRouting} />}
      </SpaceBetween>
    </Container></div>}
    <div ref={coverageCard}><Container header={<Header variant="h2" description={[
      providerNames[readiness?.metric_provider], readiness?.coverage_attempt && '读数保存在本轮独立接入记录',
    ].filter(Boolean).join(' · ')}>检查数据与复测条件</Header>}>
      {readiness && readiness.can_operate ? <SpaceBetween size="m">
        {coverageIssue && <Alert type="warning">{coverageIssue}</Alert>}
        <Coverage key={`${readiness.intake_revision}:${readiness.coverage_attempt || ''}:${readiness.coverage_source_revision || ''}`}
          target={{service: service.id, onboarding: true}}
          available dashboard={dashboard} endpoint="/api/team/coverage" request={teamRequest} pollable={false}
          onResult={setCoverage} onStatus={setCheckStatus} showAlertDelivery={false} saved={saved}
          canRetryFailed={canRetryFailed} buttonLabel={current || coverageIssue ? '用新窗口检查' : '检查数据'} />
      </SpaceBetween> :
        <Box color="text-body-secondary">{readiness ? '检查数据源需要此服务的事件操作权限。' : '正在核对取证权限…'}</Box>}
    </Container></div>
    {liveReady && <Alert type="success" header="服务接入已验证"
      action={<Button onClick={() => onEvents(selectedAlert)}>
        {selectedAlert ? '打开告警事件' : '进入事件工作台'}</Button>}>正式告警和复测所需的现场数据已确认。</Alert>}
  </SpaceBetween>;
}

function ReceiverMaintenance({teamRequest, version}) {
  const [receivers, setReceivers] = useState([]);
  const [receiverId, setReceiverId] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    teamRequest('/api/team/receivers', {signal: controller.signal})
      .then(rows => {if (!controller.signal.aborted) setReceivers(rows);})
      .catch(() => {if (!controller.signal.aborted) setReceivers([]);});
    return () => controller.abort();
  }, [teamRequest, version]);
  const receiver = receivers.find(item => item.id === receiverId) || receivers[0];
  if (!receiver) return null;
  const option = item => ({value: item.id, label: (item.provider_name || item.provider) + ' · ' + item.id});
  const receipt = receiver.receipt;
  return <ExpandableSection variant="container" headerText="接收器维护">
    <SpaceBetween size="m">
      <FormField label="维护接收器"><Select options={receivers.map(option)} selectedOption={option(receiver)}
        onChange={({detail}) => setReceiverId(detail.selectedOption.value)} /></FormField>
      <Box>Webhook <code>/api/team/receivers/{receiver.id}/webhook</code></Box>
      <Box>{receipt ? '最近接收 ' + when(receipt.at) + ' · 匹配 ' + receipt.matched + ' · 待归属 ' + receipt.pending +
        ' · 无效 ' + receipt.invalid + ' · 重复 ' + receipt.duplicate : '尚无接收记录。'}</Box>
      {receipt?.test > 0 && <Box>最近测试归属 {receipt.test_matched || 0}/{receipt.test}</Box>}
      {reasonCounts(receipt) && <Box>{reasonCounts(receipt)}</Box>}
      {receipt?.last_truncation && <Alert type="warning">
        {when(receipt.last_truncation.at)} 的通知有 {receipt.last_truncation.omitted} 条未随报文送达。请在监控平台核对分组和单批上限。
      </Alert>}
      {receiver.rejection && <Box>最近拒绝 {when(receiver.rejection.at)} · {routeReason(receiver.rejection.reason)}</Box>}
      {receiver.overlaps > 0 && <Alert type="warning">有 {receiver.overlaps} 对匹配规则可能同时命中不同服务。</Alert>}
      <RoutePreview key={receiver.id} receiver={receiver} teamRequest={teamRequest} />
    </SpaceBetween>
  </ExpandableSection>;
}

export default function TeamConnections({teamRequest, authenticated, dashboard, onEvents, selectedService, onService}) {
  const [services, setServices] = useState([]);
  const [version, setVersion] = useState(0);
  const [state, setState] = useState({busy: true, error: ''});
  const [onboarding, setOnboarding] = useState(null);
  const [onboardingLoaded, setOnboardingLoaded] = useState(false);
  const [onboardingBusy, setOnboardingBusy] = useState(false);
  const [onboardingError, setOnboardingError] = useState('');
  const [receiverSelection, setReceiverSelection] = useState(null);
  const [resumeRequest, setResumeRequest] = useState(null);
  const onboardingRevision = useRef(0);

  useEffect(() => {
    if (!authenticated) return undefined;
    const controller = new AbortController();
    const options = {signal: controller.signal};
    setState({busy: true, error: ''});
    teamRequest('/api/pilot/services', options).then(catalog => {
      if (controller.signal.aborted) return;
      setServices(catalog);
      setState({busy: false, error: ''});
    }).catch(error => {
      if (!controller.signal.aborted) {setServices([]); setState({busy: false, error: error.message});}
    });
    return () => controller.abort();
  }, [authenticated, teamRequest, version]);

  useEffect(() => {
    if (!authenticated) return undefined;
    const controller = new AbortController();
    let reading = false;
    async function refreshOnboarding() {
      if (reading || document.visibilityState !== 'visible') return;
      reading = true;
      const revision = onboardingRevision.current;
      try {
        const record = await teamRequest('/api/team/onboarding-record', {signal: controller.signal});
        if (!controller.signal.aborted && revision === onboardingRevision.current) {
          setOnboarding(record);
          setOnboardingLoaded(true);
          setOnboardingError('');
        }
      } catch (error) {
        if (!controller.signal.aborted && revision === onboardingRevision.current) {
          setOnboardingLoaded(true);
          setOnboardingError(error.message);
        }
      } finally {reading = false;}
    }
    refreshOnboarding();
    const timer = setInterval(refreshOnboarding, 5000);
    document.addEventListener('visibilitychange', refreshOnboarding);
    return () => {
      controller.abort();
      clearInterval(timer);
      document.removeEventListener('visibilitychange', refreshOnboarding);
    };
  }, [authenticated, teamRequest]);

  async function updateOnboarding(body) {
    setOnboardingBusy(true);
    setOnboardingError('');
    onboardingRevision.current += 1;
    try {
      const result = await teamRequest('/api/team/onboarding-record', {body});
      onboardingRevision.current += 1;
      setOnboarding(result);
      setOnboardingLoaded(true);
    } catch (error) {
      onboardingRevision.current += 1;
      setOnboardingError(error.message);
    } finally {setOnboardingBusy(false);}
  }

  if (!authenticated) return <Alert type="info">请先连接公司账号，再查看授权的服务和告警接收器。</Alert>;
  const activeSetup = onboarding && !onboarding.finished_at ? onboarding : null;
  const serviceId = selectedService || activeSetup?.scope;
  const service = serviceId ? services.find(item => item.id === serviceId) : onboardingLoaded ? services[0] : null;
  const preferredReceiver = receiverSelection?.scope === service?.id ? receiverSelection?.receiver :
    activeSetup?.scope === service?.id ? activeSetup?.receiver : undefined;
  const serviceOption = item => ({value: item.id, label: item.name, description: item.id});
  const nextAlert = activeSetup?.next_formal_alert;
  const lastCheck = activeSetup?.coverage_check;
  const sourceIssue = coverageSourceIssues[activeSetup?.coverage_source_issue];
  const checkStatus = lastCheck ? lastCheck.total
    ? `${lastCheck.ready}/${lastCheck.total} 项可比 · ${when(lastCheck.checked_at)}`
    : '服务尚未配置必验指标'
    : activeSetup?.coverage_at ? when(activeSetup.coverage_at) : sourceIssue || '待检查';
  function resumeSetup(step) {
    if (!activeSetup?.scope) return;
    setReceiverSelection({scope: activeSetup.scope, receiver: activeSetup.receiver});
    setResumeRequest({scope: activeSetup.scope, step});
    if (selectedService !== activeSetup.scope) onService(activeSetup.scope);
  }

  return <SpaceBetween size="l">
    <Header variant="h1" description="选择一个服务，核对告警归属、平台投递和复测所需数据。"
      actions={<Button loading={state.busy} onClick={() => setVersion(value => value + 1)}>刷新配置</Button>}>监控接入</Header>
    {state.error && <Alert type="error">{state.error}</Alert>}
    <Container header={<Header variant="h2" actions={<Button loading={onboardingBusy} disabled={!onboardingLoaded}
      onClick={() => updateOnboarding({action: onboarding && !onboarding.finished_at ? 'restart' : 'start'})}>
      {onboarding?.finished_at ? '开始下一轮' : onboarding ? '重新开始计时' : '开始接入计时'}
    </Button>}>独立接入记录</Header>}>
      <SpaceBetween size="s">
        {onboardingError && <Alert type="error">{onboardingError}</Alert>}
        {!onboardingLoaded ? <Box>正在读取已保存的接入记录…</Box> : !onboarding ?
          <Box>监控地址和只读凭据准备好后开始计时。计时开始后可登记服务。</Box> :
          onboarding.binding_unavailable ? <Alert type="warning">当前账号已无法核对原绑定。
            {!onboarding.finished_at && '可在下方选择已授权的服务和接收器，沿用本轮开始时间。'}</Alert> : <>
            <Box>开始于 {when(onboarding.started_at)}{onboarding.scope ? ' · ' + onboarding.scope + ' · ' + onboarding.receiver : ''}</Box>
            {!onboarding.scope && <Box>选择服务和接收器，再点击「将此服务和接收器用于本轮接入」。</Box>}
            {onboarding.scope && !onboarding.finished_at && <SpaceBetween size="s">
              {!onboarding.binding_current ? <Alert type="warning"
                action={<Button onClick={() => resumeSetup('routing')}>返回绑定配置</Button>}>
                本轮绑定已变更。可沿用原开始时间重新绑定。
              </Alert> : <>
                <StepStatus title="当前服务必验数据" type={onboarding.coverage_at ? 'success' : lastCheck || sourceIssue ? 'warning' : 'pending'}
                  status={checkStatus} />
                <StepStatus title="打开新到达的正式告警" type={onboarding.viewed_at ? 'success' : 'pending'}
                  status={onboarding.viewed_at ? when(onboarding.viewed_at) : nextAlert ?
                    '已收到 · ' + when(nextAlert.received_at) : '等待本轮正式告警'} />
                <SpaceBetween direction="horizontal" size="xs">
                  {!onboarding.coverage_at && <Button onClick={() => resumeSetup('coverage')}>继续检查数据</Button>}
                  {!onboarding.viewed_at && (nextAlert ? <Button onClick={() => onEvents(nextAlert.id)}>
                    打开本轮正式告警</Button> : <Button onClick={() => resumeSetup('delivery')}>查看投递进度</Button>)}
                </SpaceBetween>
              </>}
            </SpaceBetween>}
            {onboarding.finished_at && <>
              <StatusIndicator type={onboarding.within_target ? 'success' : 'warning'}>
                接入用时 {Math.round(onboarding.finished_at - onboarding.started_at)} 秒 ·
                {onboarding.within_target ? '达到' : '超过'} 15 分钟目标
              </StatusIndicator>
              <FormField label="验收记录编号" description="填入首队试用清单的 onboarding_record。">
                <CopyToClipboard variant="inline" textToCopy={onboarding.id} copyButtonAriaLabel="复制验收记录编号"
                  copySuccessText="已复制" copyErrorText="复制失败"/>
              </FormField>
              <Button onClick={() => onEvents(onboarding.event)}>打开本轮正式告警</Button>
            </>}
          </>}
      </SpaceBetween>
    </Container>
    <TeamEnrollment teamRequest={teamRequest} version={version}
      unboundAttempt={activeSetup && !activeSetup.scope && !activeSetup.binding_unavailable ? activeSetup.id : undefined}
      onRegistered={(service, attempt) => {
        setReceiverSelection({scope: service.id, receiver: service.receiver});
        setResumeRequest({scope: service.id, step: 'routing'});
        onService(service.id);
        setVersion(value => value + 1);
        if (attempt && service.receiver) {
          updateOnboarding({action: 'bind', attempt, service: service.id, receiver: service.receiver, only_unbound: true});
        }
      }} />
    <Container>
      {services.length > 0 ? <FormField label="选择服务" errorText={selectedService && !service && !state.busy
        ? '原服务已移除或当前账号无权访问，请从授权服务中重新选择。' : undefined}>
        <Select options={services.map(serviceOption)} selectedOption={service ? serviceOption(service) : null}
          onChange={({detail}) => onService(detail.selectedOption.value)} /></FormField> :
        <Box color="text-body-secondary">{state.busy ? '正在读取服务目录…' :
          '暂无服务。可从上方登记已授权的目标，或请管理员授予接入权限。'}</Box>}
    </Container>
    {service && <IntakeFlow key={service.id} service={service} teamRequest={teamRequest} dashboard={dashboard}
      version={version} onEvents={onEvents} onboarding={onboarding} onBindOnboarding={updateOnboarding} onboardingBusy={onboardingBusy}
      preferredReceiver={preferredReceiver} onReceiver={receiver => setReceiverSelection({scope: service.id, receiver})}
      resumeRequest={resumeRequest} onResumeOpened={setResumeRequest} />}
    <ReceiverMaintenance teamRequest={teamRequest} version={version} />
  </SpaceBetween>;
}
