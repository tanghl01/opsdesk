import React, {useEffect, useState} from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Container from '@cloudscape-design/components/container';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import Header from '@cloudscape-design/components/header';
import Link from '@cloudscape-design/components/link';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Table from '@cloudscape-design/components/table';
import {isTemporaryConnectionError} from './http';
import {reasonCounts, routeReason} from './team-alert-labels';

const reasons = {
  failed: '读取失败', timeout: '超时', denied: '访问拒绝', not_configured: '连接配置缺失', blocked: '权限已失效',
  rate_limited: '限流', connection_error: '连接异常', api_error: '接口出错', invalid_output: '结果校验失败', internal_error: '内部错误',
  invalid_configuration: '模型客户端配置无效',
};
const fetched = new Intl.DateTimeFormat('zh-CN', {timeStyle: 'medium'});
const deliveryTime = new Intl.DateTimeFormat('zh-CN', {dateStyle: 'short', timeStyle: 'medium'});
const readOutcomes = {...reasons, ready: '已读取', empty: '没有匹配数据', not_read: '未读取', incomplete: '覆盖不全'};
const attentionLabels = {queued: '等待最久的事件', expired: '待恢复事件', failed: '最近中断事件'};
const queueIssues = {
  starting: '后台队列正在启动，等待第一次轮询。',
  not_running: '后台队列未运行。请在部署主机查看服务状态。',
  stalled: '后台队列已一段时间未完成轮询。请核对事件库和服务日志。',
  claim_failed: '后台队列领取任务失败。请核对事件库和服务日志。',
};

function LatestSourceFailure({failure}) {
  const windows = [
    ['基线窗', failure.baseline_end, failure.baseline_outcome],
    ['当前窗', failure.current_end, failure.current_outcome],
  ];
  return <SpaceBetween size="xxs">
    <Box color="text-body-secondary">
      {failure.title}{failure.target_id && ' · 目标 ' + failure.target_id}
    </Box>
    {windows.map(([label, end, outcome]) => end != null && <Box key={label} color="text-body-secondary">
      {label}结束于 {deliveryTime.format(end * 1000)}{outcome && ' · ' + (readOutcomes[outcome] || outcome)}
    </Box>)}
    <Box color="text-body-secondary">
      最近失败 {fetched.format(failure.at * 1000)}
      {failure.event_id && <> · <Link href={'#events/' + failure.event_id}>打开事件</Link></>}
    </Box>
  </SpaceBetween>;
}

function FailureCounts({title, rows}) {
  return <div>
    <Box fontWeight="bold">{title}</Box>
    {rows.length ? rows.map(row => <div key={[row.provider, row.reason].join('/')}>
      <Box>{row.provider && row.provider + ' · '}{reasons[row.reason] || row.reason} · {row.count} 次</Box>
      {row.latest && <LatestSourceFailure failure={row.latest}/>}
      {row.latest_started_at != null && <Box color="text-body-secondary">
        最近调查 {fetched.format(row.latest_started_at * 1000)}
        {row.event_id && <> · <Link href={'#events/' + row.event_id}>打开事件</Link></>}
      </Box>}
    </div>) : <Box color="text-body-secondary">暂无记录</Box>}
  </div>;
}

function ServiceOperations({services}) {
  const [scope, setScope] = useState('');
  const selected = services.find(row => row.id === scope) ||
    services.find(row => row.workers_expired || row.failed_events) ||
    services.find(row => row.source_failures.length || row.model_failures.length || row.model_setup_issues?.length) || services[0];
  return <ExpandableSection headerText="按服务定位">
    <SpaceBetween size="m">
      <Table items={services} trackBy="id" variant="embedded" ariaLabels={{selectionGroupLabel: '选择服务'}}
        selectionType="single" selectedItems={selected ? [selected] : []}
        onSelectionChange={({detail}) => setScope(detail.selectedItems[0]?.id || '')}
        columnDefinitions={[
          {id: 'service', header: '服务范围', cell: row => row.id},
          {id: 'queued', header: '等待处理', cell: row => <>
            {row.queued}
            {row.oldest_queued_seconds != null && <Box color="text-body-secondary">最久 {row.oldest_queued_seconds} 秒</Box>}
            {row.waiting_for_scope_slot > 0 && <Box color="text-body-secondary">等本服务空位 {row.waiting_for_scope_slot} 项</Box>}
          </>},
          {id: 'active', header: '执行中', cell: row => row.workers_expired ? <>
            {row.active}<Box color="text-status-warning">{row.workers_expired} 项待恢复</Box></> : row.active},
          {id: 'failed', header: '中断事件', cell: row => row.failed_events},
          {id: 'reads', header: '取数异常次数', cell: row => row.source_failures.reduce((total, failure) => total + failure.count, 0)},
          {id: 'models', header: '模型调用异常', cell: row => row.model_failures.reduce((total, failure) => total + failure.count, 0)},
          {id: 'model-setup', header: '模型配置异常', cell: row =>
            (row.model_setup_issues || []).reduce((total, issue) => total + issue.count, 0)},
        ]} empty={<Box textAlign="center">当前授权范围内没有排队任务、执行中任务或异常记录。</Box>}/>
      {selected && <SpaceBetween size="m">
        {Object.keys(selected.attention).length > 0 && <ColumnLayout columns={3} variant="text-grid">
          {Object.entries(attentionLabels).map(([kind, title]) => {
            const event = selected.attention[kind];
            return event && <div key={kind}>
              <Box fontWeight="bold">{title}</Box>
              <Link href={'#events/' + event.id}>{event.title || '打开事件'}</Link>
              <Box color="text-body-secondary">更新于 {fetched.format(event.updated_at * 1000)}</Box>
            </div>;
          })}
        </ColumnLayout>}
        <ColumnLayout columns={3} variant="text-grid">
          <FailureCounts title="该服务近 15 分钟数据源异常" rows={selected.source_failures}/>
          <FailureCounts title="该服务近 15 分钟模型调用异常" rows={selected.model_failures}/>
          <FailureCounts title="该服务近 15 分钟模型配置异常" rows={selected.model_setup_issues || []}/>
        </ColumnLayout>
      </SpaceBetween>}
    </SpaceBetween>
  </ExpandableSection>;
}

function AlertIntake({receivers}) {
  return <ExpandableSection headerText="告警接收">
    <SpaceBetween size="s">
      <Table items={receivers} trackBy="id" variant="embedded" columnDefinitions={[
        {id: 'receiver', header: '接收器', cell: row => <>
          {row.provider_name}<Box color="text-body-secondary">{row.id}</Box>
        </>},
        {id: 'received', header: '最近接收', cell: row => {
          const receipt = row.receipt;
          return receipt ? <>
            {deliveryTime.format(receipt.at * 1000)}
            <Box color="text-body-secondary">
              已归属 {receipt.matched} · 待归属 {receipt.pending} · 重复 {receipt.duplicate}
            </Box>
            {receipt.test > 0 && <Box color="text-body-secondary">测试 {receipt.test_matched}/{receipt.test}</Box>}
          </> : '尚无接收记录';
        }},
        {id: 'issue', header: '投递问题', cell: row => {
          const rejection = row.rejection;
          const receipt = row.receipt;
          const newerRejection = rejection && (!receipt || rejection.at > receipt.at);
          const details = reasonCounts(receipt);
          return <SpaceBetween size="xs">
            {!row.credential_configured && <StatusIndicator type="warning">接收凭据未配置</StatusIndicator>}
            {rejection && <StatusIndicator type={newerRejection ? 'warning' : 'info'}>
              {newerRejection ? '最近拒绝' : '此前拒绝'} · {deliveryTime.format(rejection.at * 1000)} · {routeReason(rejection.reason)}
            </StatusIndicator>}
            {details && <Box color="text-body-secondary">{details}</Box>}
            {receipt?.last_truncation && <Box color="text-status-warning">
              {deliveryTime.format(receipt.last_truncation.at * 1000)} · 发送端截断 {receipt.last_truncation.omitted} 条
            </Box>}
            {!rejection && !details && !receipt?.last_truncation && row.credential_configured && '—'}
          </SpaceBetween>;
        }},
        {id: 'pending', header: '当前待归属', cell: row => row.latest_pending_event
          ? <Link href={'#events/' + row.latest_pending_event}>{row.pending_count} 条 · 打开最新一条</Link>
          : row.pending_count},
      ]} />
      <Link href="#connections">前往监控接入核对服务绑定或测试投递</Link>
    </SpaceBetween>
  </ExpandableSection>;
}

export default function TeamOperations({teamRequest}) {
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    let checking = false;
    async function read() {
      if (checking || controller.signal.aborted || document.visibilityState !== 'visible') return;
      checking = true;
      try {
        const result = await teamRequest('/api/team/operations', {signal: controller.signal});
        if (!controller.signal.aborted) {setData(result); setError('');}
      } catch (failure) {
        if (!controller.signal.aborted) {
          if (!isTemporaryConnectionError(failure)) setData(null);
          setError(failure.message);
        }
      } finally {
        checking = false;
      }
    }
    read();
    const timer = setInterval(read, 15_000);
    document.addEventListener('visibilitychange', read);
    return () => {
      controller.abort();
      clearInterval(timer);
      document.removeEventListener('visibilitychange', read);
    };
  }, [teamRequest]);

  return <Container header={<Header variant="h2" description={data && '最近更新 ' + fetched.format(data.at * 1000)}>
    工作台运行状态
  </Header>}>
    <SpaceBetween size="m">
      {error && <Alert type="warning">{error}</Alert>}
      {data?.receivers?.length > 0 && <AlertIntake receivers={data.receivers}/>}
      {data?.scopes > 0 ? <>
        {queueIssues[data.queue_runner] && <Alert type={data.queue_runner === 'starting' ? 'info' : 'warning'}>
          {queueIssues[data.queue_runner]}
        </Alert>}
        <ColumnLayout columns={3} variant="text-grid">
          <div><Box fontWeight="bold">等待处理</Box><Box>{data.queued}</Box>
            {data.oldest_queued_seconds != null && <Box color="text-body-secondary">最久等待 {data.oldest_queued_seconds} 秒</Box>}
            {data.waiting_for_scope_slot > 0 && <Box color="text-body-secondary">其中 {data.waiting_for_scope_slot} 项在等对应服务空位</Box>}
          </div>
          <div><Box fontWeight="bold">执行中</Box><Box>{data.active}</Box>
            {data.workers_expired > 0 && <StatusIndicator type="warning">有 {data.workers_expired} 项待恢复</StatusIndicator>}</div>
          <div><Box fontWeight="bold">任务中断</Box><Box>{data.failed_events}</Box></div>
        </ColumnLayout>
        <ColumnLayout columns={3} variant="text-grid">
          <FailureCounts title="近 15 分钟数据源异常" rows={data.source_failures}/>
          <FailureCounts title="近 15 分钟模型调用异常" rows={data.model_failures}/>
          <FailureCounts title="近 15 分钟模型配置异常" rows={data.model_setup_issues || []}/>
        </ColumnLayout>
        {data.services && <ServiceOperations services={data.services}/>}
      </> : data ? <Box color="text-body-secondary">当前账号没有可查看的服务。</Box> :
        !error && <StatusIndicator type="loading">正在读取工作台状态</StatusIndicator>}
    </SpaceBetween>
  </Container>;
}
