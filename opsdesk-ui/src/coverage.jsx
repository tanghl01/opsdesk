import React, {useEffect, useState} from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Table from '@cloudscape-design/components/table';
import Toggle from '@cloudscape-design/components/toggle';
import {api} from './http';

const when = value => value == null ? '未取得' : new Date(value * 1000).toLocaleString('zh-CN', {hour12: false});
const value = (number, unit = '') => number == null ? '—' : number.toLocaleString('zh-CN', {maximumFractionDigits: 3}) + (unit ? ' ' + unit : '');
const health = {
  ready: ['success', '可读'],
  missing: ['warning', '缺数据'],
  low_samples: ['warning', '样本不足'],
  denied: ['error', '权限不足'],
  timeout: ['error', '读取超时'],
  unavailable: ['error', '读取失败'],
  down: ['error', '全部目标抓取失败'],
  degraded: ['warning', '部分目标抓取失败'],
  not_configured: ['warning', '目标配置待检查'],
  empty: ['warning', '窗口中无匹配序列'],
};
const connectorNames = {loki: 'Loki 日志', tempo: 'Tempo 追踪', grafana: 'Grafana 变更记录'};
const intakeRetryGuidance = {
  denied: '请数据源管理员核对只读账号的权限和查询范围，再补查此项。',
  timeout: '检查工作台到指标目标的网络连接，或等数据源恢复后补查。',
  unavailable: '核对指标目标的服务状态，恢复后补查。',
  not_configured: '核对该指标的目标、绑定和只读凭据。如果改了服务配置，请用新窗口检查。',
  missing: '核对目标标签和指标采集。如果原窗口没有数据，请用新窗口检查。',
};

function Status({state}) {
  const [type, label] = health[state] || health.missing;
  return <StatusIndicator type={type}>{label}</StatusIndicator>;
}

function AlertDelivery({delivery}) {
  if (delivery.state === 'missing_route') return <Alert type="warning">该服务尚无接收器路由。</Alert>;
  if (delivery.state === 'restricted') return <Alert type="info">告警投递记录由该接收器的审核组核对。</Alert>;
  return <Table items={delivery.receivers} trackBy="id"
    header={<Header variant="h3" description="投递记录来自当前路由中的已认证请求。">告警投递验证</Header>}
    columnDefinitions={[
      {id: 'name', header: '接收器', cell: row => row.id},
      {id: 'real', header: '最近正式触发', cell: row => when(row.last_live_at)},
      {id: 'test', header: '最近测试归属', cell: row => when(row.last_test_at)},
      {id: 'state', header: '状态', cell: row => !row.credential_configured ? <StatusIndicator type="warning">凭据待配置</StatusIndicator> :
        <StatusIndicator type={row.last_live_at || row.last_test_at ? 'success' : 'pending'}>
          {row.last_live_at ? '正式告警已验证' : row.last_test_at ? '测试投递已验证' : '待验证投递'}
        </StatusIndicator>},
      {id: 'agent', header: '自动调查', cell: row => row.auto_investigate ? '已启用' : '待人工发起'},
    ]} />;
}

function InstanceCoverage({row}) {
  const coverage = row.instance_coverage;
  return <ExpandableSection headerText={`逐实例可比 ${coverage.ready}/${coverage.total}`}>
    {!coverage.complete && <Box color="text-body-secondary">至少一个窗口的实例指标或样本读取不完整。</Box>}
    <Table items={coverage.instances} trackBy="instance" columnDefinitions={[
      {id: 'instance', header: '实例', cell: item => item.instance},
      {id: 'samples', header: '调查 / 基线样本量', cell: item => item.samples.map(sample => value(sample)).join(' / ')},
      {id: 'state', header: '数据状态', cell: item => <Status state={item.state} />},
    ]} />
  </ExpandableSection>;
}

export default function Coverage({target, available, dashboard, endpoint = '/api/opsdesk/investigation/coverage',
  request = api, pollable = true, onResult, onStatus, showAlertDelivery = true, saved, canRetryFailed, buttonLabel = '检查数据'}) {
  const key = JSON.stringify(target);
  const [click, setClick] = useState(null);
  const [polling, setPolling] = useState(false);
  const [view, setView] = useState(null);
  const refresh = polling && available && !target.at;
  useEffect(() => {
    if (!available || (!refresh && click?.key !== key)) return undefined;
    let busy = false;
    const controller = new AbortController();
    async function read() {
      if (busy || controller.signal.aborted) return;
      busy = true;
      onStatus?.('checking');
      setView(previous => ({key, data: previous?.key === key ? previous.data : null, busy: true, error: ''}));
      try {
        const body = JSON.parse(key);
        if (click?.retryFailed && !refresh) {
          body.retry_failed = true;
          body.retry_checked_at = click.checkedAt;
          if (click.probe) body.retry_probe = click.probe;
          if (click.source) body.retry_source = click.source;
          if (click.target) body.retry_target = click.target;
        }
        const data = await request(endpoint, {body, signal: controller.signal});
        if (!controller.signal.aborted) {
          setView({key, data, busy: false, error: ''});
          onResult?.(data);
          onStatus?.('done');
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          setView({key, data: null, busy: false, error: error.message});
          onResult?.(null);
          onStatus?.('failed');
        }
      } finally {busy = false;}
    }
    const pending = setTimeout(read, refresh ? 950 : 0);
    const interval = refresh ? setInterval(read, 30_000) : null;
    return () => {controller.abort(); clearTimeout(pending); clearInterval(interval);};
  }, [available, key, refresh, click, endpoint, request, onResult, onStatus]);

  const current = available && view?.key === key ? view : null;
  const local = current?.data;
  const latest = local && (!saved || local.checked_at >= saved.checked_at) ? local : saved;
  const data = available ? latest : null;
  const signal = data?.signal;
  const recovery = data?.recovery_coverage;
  const recoveryReady = recovery?.total > 0 && recovery.ready === recovery.total;
  const hasMetric = data?.metrics.some(item => item.current != null);
  const partial = signal?.state === 'empty' && hasMetric;
  const retryTarget = (id, state, label = id) => target.onboarding && data?.checked_at != null &&
    data.metric_routes && state !== 'ready' && <Button variant="inline-link" formAction="none" disabled={current?.busy}
      ariaLabel={'补查指标目标 ' + label}
      onClick={() => setClick({key, retryFailed: true, target: id, checkedAt: data.checked_at})}>
      补查此目标
    </Button>;
  return <div className="service-rule"><SpaceBetween size="m">
    <Header variant="h3" description="用所选接入和时间窗读取现场信号。结果显示可用性、缺测和样本量。"
      actions={<SpaceBetween direction="horizontal" size="xs">
        {dashboard && <Button href={dashboard} target="_blank" iconName="external" formAction="none">Grafana</Button>}
        {canRetryFailed && <Button formAction="none" disabled={!available || current?.busy}
          onClick={() => setClick({key, retryFailed: true, checkedAt: data.checked_at})}>补查未通过项</Button>}
        <Button formAction="none" disabled={!available} loading={current?.busy}
          onClick={() => setClick({key})}>{buttonLabel}</Button>
      </SpaceBetween>}>数据可读性</Header>
    {pollable && <Toggle checked={refresh} disabled={!available || Boolean(target.at)} onChange={({detail}) => {
      if (!detail.checked) {
        setClick(null);
        setView(previous => previous ? {...previous, busy: false} : null);
      }
      setPolling(detail.checked);
    }}>持续刷新（30 秒）</Toggle>}
    {!current && !data && <Box color="text-body-secondary">{available ? '当前选择尚未检查。' : '选择服务、监控接入或 Prometheus job 后可检查。'}</Box>}
    {current?.busy && <StatusIndicator type="loading">正在查询监控</StatusIndicator>}
    {current?.error && <Alert type="error">{current.error}</Alert>}
    {data?.checked_at && saved && <Box color="text-body-secondary">已保存的最近检查 · {when(data.checked_at)}</Box>}
    {canRetryFailed && <Box color="text-body-secondary">补查沿用上次窗口。需要更多新样本时，使用新窗口检查。</Box>}
    {data && <>
      {showAlertDelivery && data.alert_delivery && <AlertDelivery delivery={data.alert_delivery} />}
      {recovery && <Alert type={recoveryReady ? 'success' : 'warning'}
        header={recovery.total ? `复测必验指标可读 ${recovery.ready}/${recovery.total}` : '服务尚未配置必验指标'}>
        {!recovery.total ? '请在服务目录配置必验指标和最低样本量，再检查数据。' :
          recoveryReady ? '两个窗口都有所需读数和样本量。' :
          '还有必验项无法比较。请查看下方对应目标的查询状态和样本量。'}
      </Alert>}
      <ColumnLayout columns={2} variant="text-grid">
        <div><Box fontWeight="bold">默认指标数据源</Box><Box>{data.address || '未配置有效地址'}</Box>
          <Box>{partial ? <StatusIndicator type="warning">已有业务指标，接入信号缺测</StatusIndicator> :
            <Status state={signal.state} />}</Box>
          {signal.detail && <Box color="text-body-secondary">{signal.detail}</Box>}
          {retryTarget('default', signal.state, '默认指标数据源')}</div>
        <div><Box fontWeight="bold">当前信号 · {signal.metric}</Box>
          {signal.series != null && <Box>调查窗 {signal.series} 条序列 · 基线窗 {signal.baseline_series} 条序列</Box>}
          {signal.healthy_series != null && <Box>最近抓取成功 {signal.healthy_series} / {signal.series} 个目标</Box>}
          {signal.last_sample != null && <Box>最近可见样本 {when(signal.last_sample)}</Box>}</div>
      </ColumnLayout>
      <Box color="text-body-secondary">检查时间 {when(data.checked_at)} · 调查窗 {when(data.current[0])} — {when(data.current[1])} · 基线窗 {when(data.baseline[0])} — {when(data.baseline[1])}</Box>
      <ExpandableSection headerText="查询范围">
        <Box>{Object.entries(data.labels).map(([name, filter]) => name + '=' + filter).join(' · ')}</Box>
      </ExpandableSection>
      {data.metric_targets?.length > 0 && <Table items={data.metric_targets} trackBy="id"
        header={<Header variant="h3">分层指标目标</Header>} columnDefinitions={[
          {id: 'target', header: '目标', cell: row => row.id},
          {id: 'labels', header: '查询范围', cell: row =>
            Object.entries(row.labels).map(([name, filter]) => name + '=' + filter).join(' · ')},
          {id: 'availability', header: '状态', cell: row => <><Status state={row.signal.state} />
            {row.signal.detail && <Box color="text-body-secondary">{row.signal.detail}</Box>}
            {retryTarget(row.id, row.signal.state)}</>},
          {id: 'sample', header: '最近可见样本', cell: row => when(row.signal.last_sample)},
        ]} />}
      {data.metrics.length > 0 && <Table items={data.metrics} trackBy="probe" columnDefinitions={[
        {id: 'metric', header: '指标', cell: row => <>{row.title}{row.required && <Box color="text-body-secondary">服务必验</Box>}</>},
        ...(data.metric_targets?.length > 0 ? [{id: 'target', header: '指标目标', cell: row => row.metric_target?.id || '—'}] : []),
        {id: 'current', header: '调查窗', cell: row => value(row.current, row.unit)},
        {id: 'baseline', header: '基线窗', cell: row => value(row.baseline, row.unit)},
        {id: 'samples', header: '样本量 · 调查/基线', cell: row => row.required ?
          row.samples.map(sample => value(sample)).join(' / ') + '（最低 ' + row.min_samples + '）' : '—'},
        {id: 'state', header: '数据状态', cell: row => {
          const guidance = target.onboarding && (row.state === 'low_samples'
            ? '此窗口的样本少于最低要求。等有足够采样后，点击上方的「用新窗口检查」。'
            : intakeRetryGuidance[row.state]);
          return <SpaceBetween size="xxs">
            <Status state={row.state} />
            {row.instance_coverage && <InstanceCoverage row={row} />}
            {row.state !== 'ready' && row.detail && <Box color="text-body-secondary">{row.detail}</Box>}
            {guidance && <Box color="text-body-secondary">{guidance}</Box>}
            {target.onboarding && data.checked_at != null && intakeRetryGuidance[row.state] && data.metric_routes &&
              <Button variant="inline-link" formAction="none" disabled={current?.busy}
                ariaLabel={'补查 ' + row.title}
                onClick={() => setClick({key, retryFailed: true, probe: row.probe, checkedAt: data.checked_at})}>
                补查此项</Button>}
          </SpaceBetween>;
        }},
      ]} />}
      {data.sources.length > 0 && <ColumnLayout columns={3}>
        {data.sources.map(source => <div key={source.source}>
          <Box fontWeight="bold">{connectorNames[source.source]}</Box>
          <Status state={source.state} />
          <Box color="text-body-secondary">{source.samples == null ? source.detail : '窗口内返回 ' + source.samples + ' 条匹配结果'}</Box>
          {target.onboarding && data.checked_at != null && data.metric_routes && intakeRetryGuidance[source.state] &&
            <Button variant="inline-link" formAction="none" disabled={current?.busy}
              ariaLabel={'补查 ' + connectorNames[source.source]}
              onClick={() => setClick({key, retryFailed: true, source: source.source, checkedAt: data.checked_at})}>
              补查此数据源</Button>}
        </div>)}
      </ColumnLayout>}
    </>}
  </SpaceBetween></div>;
}
