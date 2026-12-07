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
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Table from '@cloudscape-design/components/table';
import Textarea from '@cloudscape-design/components/textarea';
import {investigationIssueLabels} from './event-evidence';
import {downloadJson} from './http';

const outcomes = [
  {value: 'faster', label: '更快找到证据'},
  {value: 'narrower', label: '缩小了排查范围'},
  {value: 'recovery', label: '帮助核对处置效果'},
  {value: 'no_help', label: '这次没有帮助'},
];
const adoption = [
  {value: 'used', label: '已采用'},
  {value: 'partly_used', label: '部分采用'},
  {value: 'unused', label: '未采用'},
];

const windows = [{value: '7', label: '近 7 天'}, {value: '14', label: '近 14 天'}];
const allServices = {value: '', label: '全部授权服务'};
const dateTime = new Intl.DateTimeFormat('zh-CN', {dateStyle: 'short', timeStyle: 'short'});
const amount = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 1});
const firstEvidenceStates = {queued: '等待取证', running: '正在调查', pausing: '等待暂停', paused: '已暂停',
  human: '人工接管', failed: '调查中断', complete: '调查已结束', closed: '已关单'};
const eventColumns = [
  {id: 'event', header: '事件', cell: row => <Link href={'#events/' + row.id}>{row.title || '打开事件'}</Link>},
  {id: 'service', header: '服务范围', cell: row => row.scope},
  {id: 'created', header: '告警入库时间', cell: row => dateTime.format(row.created * 1000)},
];

export function TrialActivity({teamRequest}) {
  const [expanded, setExpanded] = useState(false);
  const [window, setWindow] = useState(windows[1]);
  const [service, setService] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [loaded, setLoaded] = useState(null);
  const [error, setError] = useState(null);
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState(null);
  const exportRequest = useRef(null);
  const query = new URLSearchParams({days: window.value, ...(service && {service})}).toString();
  const requestKey = query + ':' + refresh;
  useEffect(() => {
    if (!expanded) return undefined;
    const controller = new AbortController();
    teamRequest('/api/team/trial/activity?' + query, {signal: controller.signal})
      .then(data => {if (!controller.signal.aborted) setLoaded({key: requestKey, data});})
      .catch(failure => {if (!controller.signal.aborted) setError({key: requestKey, message: failure.message});});
    return () => controller.abort();
  }, [expanded, teamRequest, query, requestKey]);
  useEffect(() => () => exportRequest.current?.abort(), [expanded, teamRequest, query]);

  async function exportActivity() {
    if (exportRequest.current) return;
    const controller = new AbortController();
    exportRequest.current = controller;
    setExporting(true);
    setExportError(null);
    try {
      const report = await teamRequest('/api/team/trial/activity?' + query + '&export=true', {signal: controller.signal});
      if (!controller.signal.aborted) {
        const date = new Date(report.end * 1000).toISOString().slice(0, 10);
        downloadJson('opsdesk-trial-' + date + '-' + window.value + 'd.json', report);
      }
    } catch (failure) {
      if (!controller.signal.aborted) setExportError({query, message: failure.message});
    } finally {
      exportRequest.current = null;
      setExporting(false);
    }
  }

  const data = loaded?.key === requestKey ? loaded.data : null;
  const failure = error?.key === requestKey && !data ? error.message : null;
  const options = [allServices, ...(loaded?.data.services || []).map(item => ({value: item.id, label: item.name, description: item.id}))];
  const onboarding = data?.onboarding;
  const intakeHref = service ? '#connections?service=' + encodeURIComponent(service) : '#connections';
  const diff = data?.median_difference_seconds;
  const comparison = diff == null ? '暂无可比记录' : diff === 0 ? '中位差为 0 秒' :
    '本次首证用时中位差 ' + amount.format(Math.abs(diff)) + ' 秒（本次' + (diff > 0 ? '更快' : '更慢') + '）';
  return <ExpandableSection variant="container" headerText="值班试用概览" expanded={expanded}
    onChange={({detail}) => setExpanded(detail.expanded)}>
    {expanded && <SpaceBetween size="m">
      <ColumnLayout columns={3}>
        <FormField label="时间范围"><Select options={windows} selectedOption={window}
          onChange={({detail}) => setWindow(detail.selectedOption)} /></FormField>
        <FormField label="服务"><Select options={options}
          selectedOption={options.find(item => item.value === service) || {value: service, label: service}}
          onChange={({detail}) => setService(detail.selectedOption.value)} /></FormField>
        <FormField label="数据"><SpaceBetween direction="horizontal" size="xs">
          <Button loading={!data && !failure} onClick={() => setRefresh(value => value + 1)}>刷新</Button>
          <Button loading={exporting} disabled={!data?.services.length} onClick={exportActivity}>下载核对记录</Button>
        </SpaceBetween></FormField>
      </ColumnLayout>
      {failure && <Alert type="error">{failure}</Alert>}
      {exportError?.query === query && <Alert type="error">{exportError.message}</Alert>}
      {data && <SpaceBetween size="m">
        <Box color="text-body-secondary">{dateTime.format(data.start * 1000)} 至 {dateTime.format(data.end * 1000)}</Box>
        {data.services.length > 0 && <SpaceBetween size="s">
          <Header variant="h3" description="统计本期开始且已绑定所选服务的接入记录。"
            actions={<Button href={intakeHref}>打开监控接入</Button>}>独立接入</Header>
          {onboarding?.bound ? <ColumnLayout columns={3} variant="text-grid">
            <div><Box fontWeight="bold">完成接入</Box><Box>{onboarding.completed}/{onboarding.bound} 轮完成</Box>
              {onboarding.restarted > 0 && <Box color="text-body-secondary">{onboarding.restarted} 轮已重开</Box>}</div>
            <div><Box fontWeight="bold">{amount.format(onboarding.target_seconds / 60)} 分钟目标</Box>
              <Box>{onboarding.completed ? `${onboarding.within_target}/${onboarding.completed} 轮在目标时间内` : '暂无完成记录'}</Box>
              {onboarding.completed > 0 && <Box color="text-body-secondary">中位 {amount.format(onboarding.median_seconds)} 秒</Box>}</div>
            <div><Box fontWeight="bold">接入待完成</Box>
              <Box>待补数据 {onboarding.waiting_for_data} 轮 · 待核对正式告警 {onboarding.waiting_for_alert} 轮</Box>
              <Box color="text-body-secondary">两项均待完成 {onboarding.waiting_for_both} 轮</Box></div>
          </ColumnLayout> : <Box color="text-body-secondary">这段时间内暂无已绑定服务的独立接入记录。</Box>}
        </SpaceBetween>}
        {data.events > 0 ? <>
          <Header variant="h3" description="首条有效证据从告警入库计时。">故障跟进</Header>
          <ColumnLayout columns={4} variant="text-grid">
            <div><Box fontWeight="bold">告警事件</Box><Box>{data.events} 件 · {data.closed} 件已关单</Box>
              <Box color="text-body-secondary">{data.with_feedback} 件已填写反馈</Box></div>
            <div><Box fontWeight="bold">首条有效证据</Box>
              <Box>{data.first_evidence_count ? '中位 ' + amount.format(data.first_evidence_median_seconds) + ' 秒' : '暂无读数'}</Box>
              <Box color="text-body-secondary">{data.first_evidence_count}/{data.investigation_requested} 件已发起调查的告警有记录</Box></div>
            <div><Box fontWeight="bold">人工补查</Box>
              <Box>{data.manual_checks_count ? '每件中位 ' + amount.format(data.manual_checks_median) + ' 次' : '暂无记录'}</Box>
              <Box color="text-body-secondary">{data.manual_checks_count} 件有次数反馈</Box></div>
            <div><Box fontWeight="bold">建议采用</Box>
              <Box>{data.adoption_reported ? data.adopted + '/' + data.adoption_reported + ' 件' : '暂无记录'}</Box>
              <Box color="text-body-secondary">基于已填写采用情况的事件，含部分采用</Box></div>
          </ColumnLayout>
          {data.awaiting_evidence.length > 0 && <Table variant="embedded" trackBy="id" items={data.awaiting_evidence}
            header={<Header variant="h3" counter={'(' + data.without_first_evidence + ')'}
              description="最多显示最近 5 件。打开事件可以查看实时进度或中断原因。">已发起调查，待取得首条有效证据</Header>}
            columnDefinitions={[...eventColumns, {id: 'state', header: '进度', cell: row =>
              investigationIssueLabels[row.issue] || firstEvidenceStates[row.state] || '待查证'}]} />}
          <Box>{comparison}{data.comparison_count > 0 && ' · ' + data.comparison_count + ' 件与值班员填报的历史同类用时比较'}</Box>
          {data.awaiting_feedback.length > 0 && <Table variant="embedded" trackBy="id" items={data.awaiting_feedback}
            header={<Header variant="h3" counter={'(' + data.closed_without_feedback + ')'} description="最多显示最近 5 件。">已关单，待补反馈</Header>}
            columnDefinitions={eventColumns} />}
        </> : <Box color="text-body-secondary">{data.services.length ? '这段时间内没有已归属的监控告警。' :
          '当前账号没有可操作的服务。'}</Box>}
      </SpaceBetween>}
    </SpaceBetween>}
  </ExpandableSection>;
}

export default function TrialFeedback({event, teamRequest, onSave}) {
  const [form, setForm] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const saved = event.trial_feedback;
  const observedSeconds = event.first_evidence_at - event.created;
  const observed = event.first_evidence_at != null && Number.isFinite(observedSeconds) && observedSeconds >= 0;
  const baseline = form?.baseline_seconds?.trim();
  const checks = form?.manual_checks?.trim();
  const invalid = baseline && (!/^\d+$/.test(baseline) || Number(baseline) < 1 || Number(baseline) > 86400);
  const invalidChecks = checks && (!/^\d+$/.test(checks) || Number(checks) > 1000);
  function open() {
    setError('');
    setForm({outcome: saved?.outcome || '', manual_steps: saved?.manual_steps || '',
      manual_checks: saved?.manual_checks == null ? '' : String(saved.manual_checks),
      recommendation_use: saved?.recommendation_use || null,
      result_id: event.result_id || null, verification_id: event.verification_id || null,
      baseline_seconds: saved?.baseline_seconds == null ? '' : String(saved.baseline_seconds)});
  }
  function set(field, value) {
    setForm(current => ({...current, [field]: value}));
  }
  async function save() {
    setBusy(true);
    setError('');
    try {
      const result = await teamRequest('/api/team/events/' + event.id + '/trial-feedback', {body: {
        ...form, baseline_seconds: baseline ? Number(baseline) : null,
        manual_checks: checks ? Number(checks) : null,
      }});
      onSave(event.id, result);
      setForm(null);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
    }
  }
  return <Container header={<Header variant="h2"
    actions={<Button onClick={open}>{saved ? '修改反馈' : '填写反馈'}</Button>}>值班反馈</Header>}>
    <Box color="text-body-secondary">{saved
      ? '已记录 · ' + (outcomes.find(option => option.value === saved.outcome)?.label || '')
      : '记录本次调查帮助了什么，以及还需人工完成的环节。'}</Box>
    {form && <Modal visible header="本次值班反馈" onDismiss={() => {if (!busy) setForm(null);}}
      footer={<Box float="right"><SpaceBetween direction="horizontal" size="s">
        <Button disabled={busy} onClick={() => setForm(null)}>取消</Button>
        <Button variant="primary" loading={busy} disabled={!form.outcome || Boolean(invalid || invalidChecks) || form.manual_steps.length > 500}
          onClick={save}>保存反馈</Button>
      </SpaceBetween></Box>}>
      <SpaceBetween size="m">
        {error && <Alert type="error">{error}</Alert>}
        <FormField label="本次主要帮助">
          <Select options={outcomes} selectedOption={outcomes.find(option => option.value === form.outcome) || null}
            placeholder="选择实际效果" disabled={busy} onChange={({detail}) => set('outcome', detail.selectedOption.value)} />
        </FormField>
        <FormField label="仍需人工处理的环节（选填）" errorText={form.manual_steps.length > 500 ? '最多 500 字' : undefined}>
          <Textarea value={form.manual_steps} disabled={busy} onChange={({detail}) => set('manual_steps', detail.value)} />
        </FormField>
        <FormField label="人工补查次数（选填）" description="填写值班员为补足证据额外查询的次数，0 表示无需补查。"
          errorText={invalidChecks ? '请输入 0 到 1000 的整数。' : undefined}>
          <Input type="number" value={form.manual_checks} disabled={busy}
            onChange={({detail}) => set('manual_checks', detail.value)} />
        </FormField>
        <FormField label="是否采用建议（选填）">
          <Select options={[{value: '', label: '暂不记录'}, ...adoption]}
            selectedOption={adoption.find(option => option.value === form.recommendation_use) || null}
            placeholder="选择实际情况" disabled={busy}
            onChange={({detail}) => set('recommendation_use', detail.selectedOption.value || null)} />
        </FormField>
        <FormField label="此前同类事件找到首条证据的用时（秒，选填）"
          description={observed ? '本次从告警入库到首条有效证据用了 ' + amount.format(observedSeconds) + ' 秒。请填写有记录可比的历史用时。' :
            '本次还没有首条有效证据的计时。有可比历史记录时再填写。'}
          errorText={invalid ? '请输入 1 到 86400 的整数。' : undefined}>
          <Input type="number" value={form.baseline_seconds} disabled={busy}
            onChange={({detail}) => set('baseline_seconds', detail.value)} />
        </FormField>
      </SpaceBetween>
    </Modal>}
  </Container>;
}
