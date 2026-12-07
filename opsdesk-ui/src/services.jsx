import React, {useEffect, useState} from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Container from '@cloudscape-design/components/container';
import FormField from '@cloudscape-design/components/form-field';
import Header from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import Link from '@cloudscape-design/components/link';
import Multiselect from '@cloudscape-design/components/multiselect';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Table from '@cloudscape-design/components/table';
import {api} from './http';

export const newRule = () => ({probe: '', threshold: '', min_samples: ''});
export const recoveryValid = rules => rules.every(rule => rule.probe && String(rule.threshold).trim() &&
  Number(rule.threshold) >= 0 && Number.isInteger(Number(rule.min_samples)) && Number(rule.min_samples) > 0);
export const serializeRecovery = rules => rules.map(rule => ({probe: rule.probe,
  threshold: Number(rule.threshold), min_samples: Number(rule.min_samples)}));
const newService = () => ({
  name: '', environment: '', cluster: '', owner: '', bindings: [], primary_binding: '', dependencies: [],
  recovery: [newRule()], strategy_id: null,
});
const recoveryProfileNames = {custom: '自定义', http: 'HTTP 接口', inference: '模型推理', availability: '实例可用性'};

function TextField({label, value, change, description, type = 'text'}) {
  return <FormField label={label} description={description}>
    <Input type={type} value={String(value ?? '')} onChange={({detail}) => change(detail.value)} />
  </FormField>;
}

export function RecoveryFields({options, rules, update}) {
  function change(index, fields) {
    update(rules.map((rule, i) => i === index ? {...rule, ...fields} : rule));
  }
  return <Container header={<Header variant="h2">恢复验收标准</Header>}>
    <SpaceBetween size="m">
      {rules.map((rule, index) => {
        const selected = options.find(metric => metric.value === rule.probe);
        return <div className="service-rule" key={index}>
          <ColumnLayout columns={3}>
            <FormField label="必验指标">
              <Select options={options} selectedOption={selected || null} placeholder="选择指标"
                onChange={({detail}) => change(index, {probe: detail.selectedOption.value, threshold: ''})} />
            </FormField>
            <TextField type="number" label={selected ? (selected.direction === 'min' ? '最小值' : '最大值') + '（' + selected.unit + '）' : '通过阈值'}
              value={rule.threshold} change={threshold => change(index, {threshold})} />
            <TextField type="number" label="最低样本量" value={rule.min_samples}
              description={selected?.sample_title} change={min_samples => change(index, {min_samples})} />
          </ColumnLayout>
          {rules.length > 1 && <Button variant="link" formAction="none"
            onClick={() => update(rules.filter((_, i) => i !== index))}>移除规则</Button>}
        </div>;
      })}
      <Button formAction="none" disabled={rules.length >= 6}
        onClick={() => update([...rules, newRule()])}>添加必验指标</Button>
    </SpaceBetween>
  </Container>;
}

export default function Services({context, teamRequest, authenticated, onConnection, onInvestigate}) {
  const team = context.mode === 'team';
  const [services, setServices] = useState([]);
  const [bindings, setBindings] = useState([]);
  const [probes, setProbes] = useState([]);
  const [editing, setEditing] = useState(null);
  const [form, setForm] = useState(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [expanded, setExpanded] = useState('');
  const [templateId, setTemplateId] = useState(null);

  useEffect(() => {
    if (team && !authenticated) {
      setServices([]);
      setLoading(false);
      return undefined;
    }
    let active = true;
    setLoading(true);
    setError('');
    const catalog = team ? teamRequest('/api/pilot/catalog') : api('/api/opsdesk/services');
    Promise.all([catalog, team ? Promise.resolve([]) : api('/api/opsdesk/bindings')]).then(([data, entries]) => {
      if (!active) return;
      setServices(data.services);
      setProbes((data.recovery_options || []).map(row => ({...row, value: row.probe, label: row.title})));
      setBindings(entries);
    }).catch(e => { if (active) setError(e.message); })
      .finally(() => { if (active) setLoading(false); });
    return () => {active = false;};
  }, [team, teamRequest, authenticated]);

  function begin(item) {
    setEditing(item);
    setTemplateId(null);
    setForm(item ? {...newService(), name: item.name, environment: item.environment, cluster: item.cluster,
      owner: item.owner, bindings: item.bindings, primary_binding: item.primary_binding,
      dependencies: item.dependencies, recovery: item.recovery, strategy_id: item.strategy_id || null} : newService());
    setError('');
  }

  function update(key, value) {
    setForm(current => ({...current, [key]: value}));
  }

  async function save(event) {
    event.preventDefault();
    if (!form) return;
    setBusy(true);
    setError('');
    try {
      const endpoint = '/api/opsdesk/services' + (editing ? '/' + editing.id : '');
      const {recovery, ...fields} = form;
      const service = await api(endpoint, {body: {...fields,
        recovery: serializeRecovery(recovery)}});
      setServices(current => [...current.filter(item => item.id !== service.id), service].sort((a, b) => a.name.localeCompare(b.name, 'zh-CN')));
      setForm(null);
      setExpanded(service.id);
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  const warning = error && <Alert type="error" dismissible onDismiss={() => setError('')}>{error}</Alert>;
  const selectedService = services.find(item => item.id === expanded);
  const options = bindings.map(item => ({
    value: item.id, label: item.name, description: item.job,
    disabled: services.some(service => service.id !== editing?.id && service.bindings?.includes(item.id)),
  }));
  const dependencyChoices = services.filter(item => item.id !== editing?.id).map(item => ({
    value: item.id, label: item.name + ' · ' + item.environment,
  }));

  if (form) {
    const chosen = options.filter(item => form.bindings.includes(item.value));
    const policies = [{value: null, label: '使用工作区默认策略'},
      ...(context.settings?.strategies || []).map(item => ({value: item.id, label: item.name}))];
    const templates = (context.settings?.templates || []).map(item => ({value: item.id, label: item.name, description: item.description}));
    const isValid = Boolean(form.name.trim() && form.environment.trim() && form.owner.trim() && form.primary_binding &&
      recoveryValid(form.recovery));
    return <form onSubmit={save}><SpaceBetween size="l">
      <Header variant="h1">{editing ? '编辑服务' : '登记服务'}</Header>
      {warning}
      <Container header={<Header variant="h2">服务范围</Header>}>
        <SpaceBetween size="m">
          <ColumnLayout columns={2}>
            <TextField label="服务名称" value={form.name} change={value => update('name', value)} />
            <TextField label="环境" value={form.environment} change={value => update('environment', value)} />
            <TextField label="集群（选填）" value={form.cluster} change={value => update('cluster', value)} />
            <TextField label="负责人或值班团队" value={form.owner} change={value => update('owner', value)} />
          </ColumnLayout>
          <FormField label="依赖服务（选填）">
            <Multiselect options={dependencyChoices} selectedOptions={dependencyChoices.filter(item => form.dependencies.includes(item.value))}
              placeholder="关联已有服务" onChange={({detail}) => update('dependencies', detail.selectedOptions.map(item => item.value))} />
          </FormField>
        </SpaceBetween>
      </Container>
      <Container header={<Header variant="h2">监控绑定</Header>}>
        <SpaceBetween size="m">
          <FormField label="接入配置" description="匹配该接入的告警会自动归到当前服务。">
            <Multiselect options={options} selectedOptions={chosen} placeholder="选择已保存的监控接入"
              onChange={({detail}) => {
                const selected = detail.selectedOptions.map(item => item.value);
                setForm(previous => ({...previous, bindings: selected,
                  primary_binding: selected.includes(previous.primary_binding) ? previous.primary_binding : selected[0] || ''}));
              }} />
          </FormField>
          <FormField label="默认调查接入" description="从服务目录发起调查，或 Grafana 告警匹配到此服务时，使用这个接入读取指标。">
            <Select options={chosen} selectedOption={chosen.find(item => item.value === form.primary_binding) || null}
              placeholder="选择默认接入" onChange={({detail}) => update('primary_binding', detail.selectedOption.value)} />
          </FormField>
        </SpaceBetween>
      </Container>
      <Container header={<Header variant="h2">调查与复测配置</Header>}>
        <SpaceBetween size="m">
          <FormField label="默认调查策略" description="服务收到告警或发起调查时使用。">
            <Select options={policies} selectedOption={policies.find(item => item.value === form.strategy_id) || policies[0]}
              onChange={({detail}) => update('strategy_id', detail.selectedOption.value)} />
          </FormField>
          {templates.length > 0 && <FormField label="应用恢复模板" description="应用会替换下方规则。保存服务前可以逐条修改。">
            <SpaceBetween size="s" direction="horizontal">
              <Select options={templates} selectedOption={templates.find(item => item.value === templateId) || null}
                placeholder="选择模板" onChange={({detail}) => setTemplateId(detail.selectedOption.value)} />
              <Button formAction="none" disabled={!templateId} onClick={() => {
                const template = context.settings.templates.find(item => item.id === templateId);
                update('recovery', template.recovery.map(rule => ({...rule})));
              }}>应用到规则</Button>
            </SpaceBetween>
          </FormField>}
        </SpaceBetween>
      </Container>
      <RecoveryFields options={probes} rules={form.recovery} update={value => update('recovery', value)} />
      <SpaceBetween direction="horizontal" size="s">
        <Button formAction="none" onClick={() => {setForm(null); setError('');}}>取消</Button>
        <Button variant="primary" formAction="submit" loading={busy} disabled={!isValid}>保存服务</Button>
      </SpaceBetween>
    </SpaceBetween></form>;
  }

  function condition(rule) {
    if (rule.min_value != null || rule.max_value != null) {
      return [rule.min_value != null && '≥ ' + rule.min_value, rule.max_value != null && '≤ ' + rule.max_value].filter(Boolean).join('，');
    }
    const option = probes.find(metric => metric.value === rule.probe);
    return rule.threshold == null ? '依据基线容差' : (option?.direction === 'min' ? '≥ ' : '≤ ') + rule.threshold + ' ' + (option?.unit || '');
  }
  return <SpaceBetween size="l">
    <Header variant="h1" description="集中管理告警归属、监控范围和恢复标准。"
      actions={team ? authenticated && <Button onClick={onConnection}>从监控接入登记</Button> :
        <Button variant="primary" disabled={loading || !bindings.length} onClick={() => begin(null)}>登记服务</Button>}>服务目录</Header>
    {warning}
    {team && !authenticated && <Alert type="info">连接公司账号后可查看已授权的服务目录。</Alert>}
    {!team && !loading && !bindings.length &&
      <Alert type="info" action={<Button onClick={onConnection}>添加监控接入</Button>}>先保存一个监控接入，再登记服务。</Alert>}
    <Table items={services} loading={loading} loadingText="读取服务目录" header={<Header variant="h2">服务</Header>}
      columnDefinitions={[
        {id: 'name', header: '服务名称', cell: item => <Link onFollow={() => setExpanded(item.id)}>{item.name}</Link>},
        {id: 'environment', header: '环境', cell: item => item.environment},
        {id: 'cluster', header: '集群', cell: item => item.cluster || '—'},
        {id: 'owner', header: '负责人', cell: item => item.owner},
        {id: 'checks', header: '恢复策略', cell: item => [recoveryProfileNames[item.recovery_profile], item.recovery.length + ' 项']
          .filter(Boolean).join(' · ')},
      ]} empty={<Box textAlign="center" padding="l">暂无服务。</Box>} />
    {selectedService && <Container header={<Header variant="h2" actions={(!team || selectedService.can_operate) &&
      <SpaceBetween direction="horizontal" size="s">
        {!team && <Button onClick={() => begin(selectedService)}>编辑服务</Button>}
        <Button variant="primary" onClick={() => onInvestigate(selectedService)}>调查此服务</Button>
      </SpaceBetween>}>{selectedService.name}</Header>}>
      <SpaceBetween size="m">
        <ColumnLayout columns={2}>
          <div><Box fontWeight="bold">监控来源</Box>{team ? Object.keys(selectedService.sources).join('、') :
            selectedService.bindings.map(id => bindings.find(item => item.id === id)?.name || id).join('、')}</div>
          <div><Box fontWeight="bold">依赖服务</Box>{selectedService.dependencies
            .map(id => services.find(item => item.id === id)?.name || id).join('、') || '—'}</div>
        </ColumnLayout>
        {team && selectedService.metric_targets?.length > 0 && <Table items={selectedService.metric_targets} trackBy="id"
          header={<Header variant="h3">分层指标目标</Header>} columnDefinitions={[
            {id: 'target', header: '目标', cell: item => item.id},
            {id: 'labels', header: '查询范围', cell: item =>
              Object.entries(item.labels).map(([key, value]) => key + '=' + value).join(' · ')},
            {id: 'probes', header: '探针', cell: item => item.probes.join('、')},
          ]} />}
        <Table items={selectedService.recovery}
          header={<Header variant="h3">恢复标准{selectedService.recovery_profile
            ? ' · ' + recoveryProfileNames[selectedService.recovery_profile] : ''}</Header>} columnDefinitions={[
            {id: 'probe', header: '指标', cell: rule => <>{rule.title || probes.find(item => item.value === rule.probe)?.label || rule.probe}
              {rule.per_instance && <Box color="text-body-secondary">逐实例验收</Box>}</>},
            {id: 'limit', header: '通过条件', cell: condition},
            {id: 'samples', header: '最低样本量', cell: rule => <>{rule.min_samples}
              {rule.min_traffic_ratio != null && <Box color="text-body-secondary">复测至少达到基线流量的 {
                rule.min_traffic_ratio.toLocaleString('zh-CN', {style: 'percent', maximumFractionDigits: 2})}</Box>}
            </>},
            ...(team ? [{id: 'sample_probe', header: '样本来源', cell: rule => rule.sample_title || rule.sample_probe}] : []),
          ]} />
      </SpaceBetween>
    </Container>}
  </SpaceBetween>;
}
