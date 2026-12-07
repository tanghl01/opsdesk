import React, {useEffect, useState} from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Container from '@cloudscape-design/components/container';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import FormField from '@cloudscape-design/components/form-field';
import Header from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';

const base = '/api/team/enrollment';
const providers = {prometheus: 'Prometheus 兼容接口', zabbix: 'Zabbix', cloudwatch: 'AWS CloudWatch'};
const sourceOption = source => ({value: source, label: providers[source] || source});

export default function TeamEnrollment({teamRequest, version, onRegistered, unboundAttempt}) {
  const [data, setData] = useState({profiles: [], loaded: false, error: ''});
  const [open, setOpen] = useState(false);
  const [profileId, setProfileId] = useState('');
  const [source, setSource] = useState('');
  const [targetId, setTargetId] = useState('');
  const [nameDraft, setNameDraft] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    teamRequest(base, {signal: controller.signal})
      .then(result => {
        if (!controller.signal.aborted) setData({profiles: result.profiles, loaded: true, error: ''});
      }).catch(failure => {
        if (!controller.signal.aborted) setData({profiles: [], loaded: true, error: failure.message});
      });
    return () => controller.abort();
  }, [teamRequest, version]);

  const profiles = data.profiles.filter(profile => profile.targets.some(target => !target.registered));
  const profileOption = profile => ({value: profile.id, label: profile.provider || profile.name,
    description: profile.provider ? profile.name : undefined});
  const targetOption = target => ({value: target.id, label: target.name, description: target.scope});
  const profile = profiles.find(item => item.id === profileId) || profiles[0];
  const pending = profile?.targets.filter(item => !item.registered) || [];
  const sources = [...new Set(pending.map(target => target.source))];
  const metricSource = sources.includes(source) ? source : sources[0];
  const targets = pending.filter(target => target.source === metricSource);
  const target = targets.find(item => item.id === targetId) || targets[0];
  const targetKey = target ? `${profile.id}:${target.id}:${target.revision}` : null;
  const name = nameDraft?.key === targetKey ? nameDraft.value : '';
  const submit = async event => {
    event.preventDefault();
    if (!target || target.issue || !name.trim() || busy) return;
    setBusy(true);
    setError('');
    try {
      const service = await teamRequest(base, {body: {profile: profile.id, target: target.id, name: name.trim(),
        revision: target.revision}});
      setOpen(false);
      setNameDraft(null);
      setTargetId('');
      onRegistered(service, unboundAttempt);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
    }
  };

  if (data.error) return <Alert type="error">{data.error}</Alert>;
  if (!data.loaded) return null;
  if (!profiles.length) return <Alert type="info">暂无可登记的监控目标。请从下方选择已登记服务，或请管理员添加接入配置和授权。</Alert>;
  return <Container header={<Header variant="h2"
    actions={!open && <Button variant="primary" onClick={() => setOpen(true)}>登记服务</Button>}>接入新服务</Header>}>
    {!open ? '选择已授权的监控目标，完成服务登记后即可检查投递和取数。' :
      <form onSubmit={submit}><SpaceBetween size="m">
        {error && <Alert type="error">{error}</Alert>}
        <FormField label="告警来源" description="选择管理员已授权的接入配置。每个配置对应一组可接收的告警路由。">
          <Select options={profiles.map(profileOption)} selectedOption={profileOption(profile)} disabled={busy}
            onChange={({detail}) => {setProfileId(detail.selectedOption.value); setSource(''); setTargetId(''); setNameDraft(null); setError('');}} />
        </FormField>
        <FormField label="取证来源" description="使用此接入配置授权的只读数据源。">
          <Select options={sources.map(sourceOption)} selectedOption={metricSource ? sourceOption(metricSource) : null}
            disabled={busy} onChange={({detail}) => {setSource(detail.selectedOption.value); setTargetId(''); setNameDraft(null); setError('');}} />
        </FormField>
        <FormField label="绑定服务或主机" description={target?.scope}>
          <Select options={targets.map(targetOption)} selectedOption={target ? targetOption(target) : null} disabled={busy}
            onChange={({detail}) => {setTargetId(detail.selectedOption.value); setNameDraft(null); setError('');}} />
        </FormField>
        {target && <ExpandableSection headerText="核对路由和复测条件" defaultExpanded>
          <SpaceBetween size="s">
            <Box>告警标签 · {Object.entries(target.alert_labels).map(([key, value]) => key + '=' + value).join(' · ')}</Box>
            <Box>调查窗 {target.window} · 基线偏移 {target.baseline_offset}</Box>
            <ul className="evidence-list">{target.recovery.map(rule => <li key={rule.probe}>
              {rule.title}{rule.minimum != null && ` · 下限 ${rule.minimum} ${rule.unit}`}
              {rule.maximum != null && ` · 上限 ${rule.maximum} ${rule.unit}`} · {rule.samples_title}至少 {rule.min_samples}
              {rule.min_traffic_ratio != null && ` · 复测流量至少为基线的 ${Math.round(rule.min_traffic_ratio * 100)}%`}
              {rule.per_instance && ' · 逐实例验收'}
            </li>)}</ul>
          </SpaceBetween>
        </ExpandableSection>}
        <FormField label="服务显示名称" description="用于事件工作台和服务目录。">
          <Input value={name} placeholder={target?.name} disabled={busy}
            onChange={({detail}) => setNameDraft({key: targetKey, value: detail.value})} />
        </FormField>
        {target?.issue && <Alert type="warning">{target.issue}</Alert>}
        <SpaceBetween direction="horizontal" size="s">
          <Button formAction="none" disabled={busy} onClick={() => {setOpen(false); setError('');}}>取消</Button>
          <Button variant="primary" formAction="submit" loading={busy}
            disabled={!target || Boolean(target.issue) || !name.trim() || name.length > 120}>
            {unboundAttempt ? '登记并绑定本轮接入' : '登记并检查接入'}</Button>
        </SpaceBetween>
      </SpaceBetween></form>}
  </Container>;
}
