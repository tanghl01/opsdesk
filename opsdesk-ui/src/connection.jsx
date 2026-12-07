// Adapted from cloudscape-design/demos/src/pages/wizard/root.tsx.
// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import React, {useEffect, useState} from 'react';
import Alert from '@cloudscape-design/components/alert';
import Autosuggest from '@cloudscape-design/components/autosuggest';
import Badge from '@cloudscape-design/components/badge';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Container from '@cloudscape-design/components/container';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import FormField from '@cloudscape-design/components/form-field';
import Header from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import Modal from '@cloudscape-design/components/modal';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Textarea from '@cloudscape-design/components/textarea';
import Toggle from '@cloudscape-design/components/toggle';
import Wizard from '@cloudscape-design/components/wizard';
import {api, statusMessage} from './http';
import {authentication, DeliveryFields, mappingDefaults, PayloadPreview, ProviderGuide, receiptCopy} from './alert-fields';
import Coverage from './coverage';
import {newRule, recoveryValid, RecoveryFields, serializeRecovery} from './services';

const i18nStrings = {
  stepNumberLabel: number => '第 ' + number + ' 步',
  collapsedStepsLabel: (current, total) => '第 ' + current + ' 步，共 ' + total + ' 步',
  navigationAriaLabel: '接入步骤',
  cancelButton: '返回工作台',
  previousButton: '上一步',
  nextButton: '下一步',
  submitButton: '完成接入',
};
const authOptions = [
  {label: '无凭据', value: 'none'}, {label: 'Bearer 令牌', value: 'bearer'}, {label: 'Basic 账号密码', value: 'basic'},
];
const connectorTypes = {
  loki: {name: 'Loki 日志', label: '日志范围标签', example: 'app=order-api'},
  tempo: {name: 'Tempo 链路', label: '服务范围标签', example: 'service.name=order-api'},
  grafana: {name: 'Grafana 发布标记', label: '标记范围（逗号分隔）', example: 'deploy,job:orders'},
};
const formatLabel = {native: '原始告警', template: '模板 / 转发', none: '仅指标'};
const metricSignals = [
  {label: '抓取状态 up', value: 'up'},
  {label: 'HTTP 请求数', value: 'http_requests_total'},
  {label: '推理首字样本数', value: 'vllm:time_to_first_token_seconds_count'},
  {label: '主机 CPU 指标', value: 'node_cpu_seconds_total'},
];
const hostExamples = {
  victoriametrics: 'https://vmselect.example.internal/select/0/prometheus',
  mimir: 'https://mimir.example.internal/prometheus',
  thanos: 'http://thanos-query.internal:10902',
};
const alertLabelGuide = {
  aws: '可用 alertname=告警规则名，或 CloudWatch 指标维度。',
  azure: '常用 service=订单服务，请同步配置在告警的 Custom Properties。',
  gcp: '可映射策略用户标签或资源标签，例如 project_id=项目名。',
};
const emptyHost = () => ({address: '', auth: 'none', username: '', secret: '', tenant: '', selector: ''});
const initial = () => ({name: '', job: '', label: 'service=', alert_source: 'grafana', metric_source: 'prometheus',
  useDefault: true, host: emptyHost(), connectors: {}, auto_investigate: true, use_model: true,
  delivery: 'auto', webhook_auth: 'bearer', webhook_base: '', extraLabelText: '',
  mapping: {...mappingDefaults}, metric_signal: 'up', metricLabelText: ''});

function fromBinding(item) {
  const {name, job, label, alert_source, metric_source, auto_investigate, use_model, delivery, webhook_auth} = item;
  const storedHost = profile => ({...emptyHost(), ...profile, secret: ''});
  return {...initial(), name, job, label, alert_source, metric_source,
    auto_investigate: auto_investigate ?? true, use_model: use_model ?? true, delivery, webhook_auth,
    webhook_base: item.webhook_base || '',
    extraLabelText: (item.extra_labels || []).join('\n'), mapping: {...mappingDefaults, ...item.mapping},
    metricLabelText: (item.metric_labels || []).join('\n'),
    metric_signal: item.metric_signal || 'up', useDefault: !item.host, host: storedHost(item.host),
    connectors: Object.fromEntries(Object.entries(item.connectors).map(([key, profile]) => [key, storedHost(profile)])),
  };
}

function TextField({label, value, onChange, description, readOnly, type, placeholder, autoComplete}) {
  return <FormField label={label} description={description}>
    <Input value={value} onChange={onChange && (event => onChange(event.detail.value))}
      readOnly={readOnly} type={type} placeholder={placeholder} autoComplete={autoComplete} />
  </FormField>;
}

function Copy({value, children}) {
  const [message, setMessage] = useState('');
  return <Button onClick={async () => {
    try {
      await navigator.clipboard.writeText(value);
      setMessage('已复制');
    } catch {
      setMessage('复制失败');
    }
  }}>{message || children}</Button>;
}

function HostFields({value, onChange, kind, addressHint}) {
  const update = key => next => onChange({...value, [key]: next});
  const type = connectorTypes[kind];
  return <SpaceBetween size="m">
    <ColumnLayout columns={2}>
      <TextField label="查询主机地址" value={value.address} onChange={update('address')}
        placeholder={addressHint || 'https://monitor.example.internal'} />
      <FormField label="认证方式">
        <Select options={authOptions} selectedOption={authOptions.find(option => option.value === value.auth)}
          onChange={({detail}) => onChange({...value, auth: detail.selectedOption.value, secret: '', username: ''})} />
      </FormField>
      {value.auth === 'basic' && <TextField label="只读账号" value={value.username} onChange={update('username')} />}
      {value.auth !== 'none' && <TextField label={value.auth === 'basic' ? '账号密码' : 'Bearer 令牌'}
        value={value.secret} onChange={update('secret')} type="password" autoComplete="new-password"
        description={value.has_secret ? '原主机和账号保持一致时，留空沿用已保存的凭据。' : undefined} />}
      {kind !== 'grafana' && <TextField label="租户 ID（选填）" value={value.tenant} onChange={update('tenant')}
        description="多租户网关使用 X-Scope-OrgID。" />}
      {type && <TextField label={type.label} value={value.selector} onChange={update('selector')} placeholder={type.example} />}
    </ColumnLayout>
  </SpaceBetween>;
}

function ConnectorFields({connectors, onChange}) {
  return <ExpandableSection variant="container" headerText="附加证据源（选填）">
    <SpaceBetween size="l">
      {Object.entries(connectorTypes).map(([key, type]) => <SpaceBetween key={key} size="m">
        <Toggle checked={key in connectors} onChange={({detail}) => {
          const next = {...connectors};
          if (detail.checked) next[key] = emptyHost();
          else delete next[key];
          onChange(next);
        }}>{type.name}</Toggle>
        {connectors[key] && <HostFields value={connectors[key]} kind={key}
          onChange={profile => onChange({...connectors, [key]: profile})} />}
      </SpaceBetween>)}
    </SpaceBetween>
  </ExpandableSection>;
}

function invalidHosts(config) {
  const profiles = [...Object.values(config.connectors), ...(!config.useDefault ? [config.host] : [])];
  return profiles.some(profile => !/^https?:\/\//i.test(profile.address.trim()) ||
    (profile.auth !== 'none' && !profile.secret.trim() && !profile.has_secret) || (profile.auth === 'basic' && !profile.username.trim()));
}

const serviceDraft = () => ({name: '', environment: '', cluster: '', owner: '', recovery: [newRule()]});

export default function Connection({context, onCancel, onDone, onServices}) {
  const [activeStepIndex, setActiveStepIndex] = useState(0);
  const [config, setConfig] = useState(initial);
  const [binding, setBinding] = useState(null);
  const [known, setKnown] = useState([]);
  const [metrics, setMetrics] = useState(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [showRequirements, setShowRequirements] = useState(false);
  const [rotateOpen, setRotateOpen] = useState(false);
  const [directory, setDirectory] = useState(null);
  const [serviceId, setServiceId] = useState('');
  const [draft, setDraft] = useState(serviceDraft);
  const [coverage, setCoverage] = useState(null);
  const [receiptError, setReceiptError] = useState('');
  const [directoryError, setDirectoryError] = useState('');
  const [directoryReload, setDirectoryReload] = useState(0);
  const local = context?.mode === 'local';
  const update = key => value => setConfig(current => ({...current, [key]: value}));
  const updateService = key => value => setDraft(current => ({...current, [key]: value}));
  const boundService = directory?.services.find(service => service.bindings.includes(binding?.id));
  const bindingId = binding?.id;

  useEffect(() => {
    if (!bindingId) return undefined;
    const controller = new AbortController();
    setDirectoryError('');
    api('/api/opsdesk/services', {signal: controller.signal}).then(result => {
      if (!controller.signal.aborted) setDirectory(result);
    }).catch(error => {
      if (!controller.signal.aborted) setDirectoryError(error.message);
    });
    return () => controller.abort();
  }, [bindingId, directoryReload]);

  useEffect(() => {
    if (!local) return undefined;
    let active = true;
    async function refresh() {
      try {
        const rows = await api('/api/opsdesk/bindings');
        if (active) {setKnown(rows); setReceiptError('');}
      } catch (e) {
        if (active) setReceiptError(e.message);
      }
    }
    refresh();
    const interval = activeStepIndex === 3 ? setInterval(refresh, 5000) : undefined;
    return () => { active = false; clearInterval(interval); };
  }, [local, activeStepIndex]);

  function openBinding(item) {
    if (item.id !== bindingId) {
      setDirectory(null);
      setServiceId('');
      setDraft(serviceDraft());
    }
    setBinding(item);
    setKnown(items => [item, ...items.filter(row => row.id !== item.id)]);
    setConfig(fromBinding(item));
    setMetrics(item.metrics);
    setCoverage(null);
    setError('');
    setActiveStepIndex(2);
  }

  function reset() {
    setConfig(initial());
    setBinding(null);
    setMetrics(null);
    setDirectory(null);
    setServiceId('');
    setDraft(serviceDraft());
    setCoverage(null);
    setError('');
    setActiveStepIndex(0);
  }

  async function onNavigate({detail: {requestedStepIndex}}) {
    setError('');
    if (requestedStepIndex === 2 && activeStepIndex === 1) {
      const isManual = config.alert_source === 'manual';
      if (!config.job.trim() || (!isManual && !/^[A-Za-z_][A-Za-z0-9_.-]*=.+$/.test(config.label.trim()))) {
        setError('填写目标 job 和告警标签（键=值）。');
        return;
      }
      if (invalidHosts(config)) {
        setError('检查查询地址、账号和凭据是否填完整。');
        return;
      }
      setBusy(true);
      try {
        const {useDefault, host, extraLabelText, metricLabelText, ...fields} = config;
        const base = '/api/opsdesk/bindings';
        const name = config.name.trim() || alertProfile.name + ' · ' + config.job.trim();
        const attached = await api(binding ? base + '/' + binding.id + '/settings' : base, {body: {...fields, name,
          job: config.job.trim(), label: isManual ? 'service=' + config.job.trim() : config.label.trim(),
          metric_labels: metricLabelText.split('\n').map(line => line.trim()).filter(Boolean),
          host: useDefault ? null : host, extra_labels: isManual ? [] : extraLabelText.split('\n').map(line => line.trim()).filter(Boolean)}});
        openBinding(binding?.token && !attached.token ? {...attached, token: binding.token} : attached);
      } catch (e) {
        setError(e.message);
      } finally {
        setBusy(false);
      }
      return;
    }
    if (requestedStepIndex === 3 && activeStepIndex === 2 && !boundService) {
      if (!directory || (!serviceId && (!draft.name.trim() || !draft.environment.trim() || !draft.owner.trim() ||
          !recoveryValid(draft.recovery)))) {
        setError('选择已有服务，或填写名称、环境、负责人和至少一条恢复标准。');
        return;
      }
      setBusy(true);
      try {
        const path = '/api/opsdesk/services';
        const service = await (serviceId
          ? api(path + '/' + serviceId + '/bindings/' + binding.id, {body: {}})
          : api(path, {body: {...draft, recovery: serializeRecovery(draft.recovery),
            bindings: [binding.id], primary_binding: binding.id}}));
        setDirectory(current => ({...current, services: [
          service, ...current.services.filter(item => item.id !== service.id),
        ]}));
      } catch (failure) {
        setError(failure.message);
        return;
      } finally {
        setBusy(false);
      }
    }
    setActiveStepIndex(requestedStepIndex);
  }

  async function checkMetrics() {
    setBusy(true);
    setError('');
    try {
      setMetrics(await api('/api/opsdesk/bindings/' + binding.id + '/test', {body: {}}));
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  async function rotate() {
    setBusy(true);
    setError('');
    try {
      const {token} = await api('/api/opsdesk/bindings/' + binding.id + '/rotate', {body: {}});
      setBinding({...binding, token});
      setKnown(value => value.map(item => item.id === binding.id ? {...item, received: null} : item));
      setRotateOpen(false);
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  if (!context) return <StatusIndicator type="loading">正在检查工作区</StatusIndicator>;
  if (!local) return <Alert header="团队连接由管理员配置">
    当前工作区使用公司服务目录和访问令牌。已授权服务可在智能体页发起调查和复测。
  </Alert>;

  const {alerts, metrics: backends} = context.catalog;
  const alertProfile = alerts.find(item => item.id === config.alert_source);
  const metricProfile = backends.find(item => item.id === config.metric_source);
  const groupedAlerts = [...new Set(alerts.map(item => item.group))].map(group => ({label: group,
    options: alerts.filter(item => item.group === group).map(item => ({label: item.name, value: item.id,
      description: formatLabel[item.format]}))}));
  const currentBinding = known.find(item => item.id === binding?.id) || binding;
  const received = currentBinding?.received;
  const verified = received?.validation ? received.validation === 'accepted' : received?.matched;
  const delivery = currentBinding?.delivery_evidence?.service === boundService?.id
    ? currentBinding?.delivery_evidence : null;
  const configuredBase = binding?.webhook_base || context.webhook_base;
  const receiver = binding && (configuredBase || window.location.origin) + '/api/opsdesk/webhook/' + binding.id;
  const auth = authentication.find(item => item.value === config.webhook_auth);
  const manual = alertProfile?.format === 'none';
  const recovery = coverage?.recovery_coverage;
  const recoveryReady = recovery?.total > 0 && recovery.ready === recovery.total;
  const ready = boundService && metrics?.state === 'ready' && recoveryReady && (manual || delivery?.live_at);
  const steps = [
    {
      title: '监控来源',
      description: '选择告警平台和指标查询来源。',
      content: <SpaceBetween size="l">
        <Container header={<Header variant="h2" actions={binding && <Button onClick={reset}>新建接入</Button>}>选择平台</Header>}>
          <SpaceBetween size="m">
            <ColumnLayout columns={2}>
              <FormField label="告警平台" description={alertProfile?.help}>
                <Select filteringType="auto" filteringPlaceholder="搜索监控平台" options={groupedAlerts}
                  selectedOption={alertProfile && {label: alertProfile.name, value: alertProfile.id}}
                  onChange={({detail}) => setConfig(current => ({...current, alert_source: detail.selectedOption.value,
                    delivery: 'auto', mapping: {...mappingDefaults}, label: detail.selectedOption.value === 'aws' ? 'alertname=' : 'service=',
                    webhook_auth: detail.selectedOption.value === 'gcp' ? 'basic' : 'bearer'}))} />
              </FormField>
              <FormField label="指标来源" description={metricProfile?.help}>
                <Select options={backends.map(item => ({label: item.name, value: item.id}))}
                  selectedOption={metricProfile && {label: metricProfile.name, value: metricProfile.id}}
                  onChange={({detail}) => setConfig(value => ({...value, metric_source: detail.selectedOption.value,
                    useDefault: detail.selectedOption.value === 'prometheus'}))} />
              </FormField>
            </ColumnLayout>
            <TextField label="接入名称（选填）" value={config.name} onChange={update('name')}
              placeholder="例如：生产订单服务" description="留空时用平台名称和 job 生成。" />
          </SpaceBetween>
        </Container>
        <Container header={<Header variant="h2">平台配置入口</Header>}><ProviderGuide provider={alertProfile} /></Container>
        {known.length > 0 && <Container header={<Header variant="h2">已保存的接入</Header>}>
          <SpaceBetween size="xs">{known.map(item =>
            <div className="saved-connection" key={item.id}>
              <Button variant="inline-link" onClick={() => openBinding(item)}>{item.name} · {item.job}</Button>
              <Badge color={item.metrics?.state === 'ready' ? 'green' : 'grey'}>{item.metrics?.state === 'ready' ? '查询可用' : '待测试'}</Badge>
              {item.alert_source !== 'manual' && <Badge color={item.received?.validation === 'accepted' ? 'green' : 'grey'}>
                {item.received?.validation === 'accepted' ? '投递已验证' : item.received ? '投递待检查' : '待平台投递'}
              </Badge>}
            </div>)}</SpaceBetween>
        </Container>}
      </SpaceBetween>,
    },
    {
      title: '主机、账号与权限',
      description: '配置可查询的主机和账号，限定本次接入的服务范围。',
      content: <SpaceBetween size="l">
        <Container header={<Header variant="h2">主机与账号</Header>}><SpaceBetween size="m">
          {config.metric_source === 'prometheus' && <Toggle checked={config.useDefault}
            onChange={({detail}) => update('useDefault')(detail.checked)}>使用服务器默认 Prometheus</Toggle>}
          {config.useDefault ? <ColumnLayout columns={2}>
            <TextField label="Prometheus 地址" value={context.prometheus} readOnly />
            <TextField label="服务器凭据" value={context.credential || '当前使用无凭据访问'} readOnly />
          </ColumnLayout> : <SpaceBetween size="m">
            <HostFields value={config.host} onChange={update('host')} addressHint={hostExamples[config.metric_source]} />
            <Box color="text-body-secondary">{metricProfile?.help} 填查询基址，系统会追加 /api/v1/query。</Box>
          </SpaceBetween>}
        </SpaceBetween></Container>
        <Container header={<Header variant="h2">服务范围</Header>}><SpaceBetween size="m">
          <ColumnLayout columns={2}>
            <FormField label="Prometheus job" description="查询只使用这个 job 范围。">
              <Autosuggest value={config.job} onChange={({detail}) => update('job')(detail.value)}
                options={config.useDefault ? (context.jobs || []).map(value => ({value})) : []}
                placeholder="例如：orders-gateway" empty="可直接输入主机平台的 job" />
            </FormField>
            {!manual && <TextField label="告警匹配标签" value={config.label} onChange={update('label')}
              description={alertLabelGuide[config.alert_source]} placeholder="service=order-api" />}
            <FormField label="指标验收探针" description="独立校验账号是否能读取目标 job 的时序。">
              <Select options={metricSignals} selectedOption={metricSignals.find(item => item.value === config.metric_signal)}
                onChange={({detail}) => update('metric_signal')(detail.selectedOption.value)} />
            </FormField>
          </ColumnLayout>
          <FormField label="附加指标范围（选填）" description="每行一个标签=值。与 job 一起用于连通测试和智能体的所有指标查询。">
            <Textarea value={config.metricLabelText} rows={2} placeholder={'environment=prod\nnamespace=orders'}
              onChange={({detail}) => update('metricLabelText')(detail.value)} />
          </FormField>
          {!manual && <Toggle checked={config.auto_investigate} onChange={({detail}) => update('auto_investigate')(detail.checked)}>
            收到匹配的正式告警后自动发起调查
          </Toggle>}
          {!manual && context.model && <Toggle checked={config.use_model} onChange={({detail}) => update('use_model')(detail.checked)}>
            自动调查优先使用 {context.model_name}
          </Toggle>}
          <Box color="text-body-secondary">连接用于只读取证。查询权限按主机、租户和服务范围配置。</Box>
        </SpaceBetween></Container>
        {!manual && <DeliveryFields provider={alertProfile} config={config} onChange={setConfig}
          basePlaceholder={context.webhook_base || 'https://ops.example.internal'} />}
        <ConnectorFields connectors={config.connectors} onChange={update('connectors')} />
      </SpaceBetween>,
    },
    {
      title: '绑定服务或主机',
      description: '选定收到告警后要调查的对象，并配置恢复验收标准。',
      content: binding && <SpaceBetween size="l">
        {directoryError && <Alert type="error">{directoryError}</Alert>}
        <Container header={<Header variant="h2" actions={boundService &&
          <Button onClick={onServices}>在服务目录编辑</Button>}>{binding.name}</Header>}>
          {boundService ? <Box>{boundService.name} · {boundService.environment} · {boundService.owner}</Box> :
            directory ? <SpaceBetween size="m">
              <FormField label="服务归属">
                <Select options={[{label: '登记新的服务或主机', value: ''}, ...directory.services.map(service => ({
                  label: service.name, description: [service.environment, service.cluster, service.owner].filter(Boolean).join(' · '),
                  value: service.id,
                }))]} selectedOption={serviceId ? {label: directory.services.find(service => service.id === serviceId)?.name || serviceId,
                  value: serviceId} : {label: '登记新的服务或主机', value: ''}}
                onChange={({detail}) => setServiceId(detail.selectedOption.value)} />
              </FormField>
              {!serviceId ? <ColumnLayout columns={2}>
                <TextField label="服务或主机名称" value={draft.name} onChange={updateService('name')} />
                <TextField label="环境" value={draft.environment} onChange={updateService('environment')} />
                <TextField label="集群（可选）" value={draft.cluster} onChange={updateService('cluster')} />
                <TextField label="负责人" value={draft.owner} onChange={updateService('owner')} />
              </ColumnLayout> : <Box color="text-body-secondary">沿用该服务目录里已有的默认取证接入与恢复标准。</Box>}
            </SpaceBetween> : <Button onClick={() => setDirectoryReload(value => value + 1)}>读取服务目录</Button>}
        </Container>
        {directory && !boundService && !serviceId && <RecoveryFields
          options={directory.recovery_options.map(item => ({...item, value: item.probe, label: item.title}))}
          rules={draft.recovery} update={updateService('recovery')} />}
      </SpaceBetween>,
    },
    {
      title: '核对与接通',
      description: '逐项检查服务归属、投递、只读权限和恢复指标。',
      content: binding && <SpaceBetween size="l">
        <Container header={<Header variant="h2">{boundService?.name || '服务接入状态'}</Header>}>
          <ColumnLayout columns={4} variant="text-grid">
            <div><Box fontWeight="bold">服务归属</Box><StatusIndicator type={boundService ? 'success' : 'pending'}>
              {boundService ? boundService.environment + ' · ' + boundService.owner : '待绑定'}</StatusIndicator></div>
            <div><Box fontWeight="bold">告警投递</Box><StatusIndicator type={manual || delivery?.live_at ? 'success' : 'pending'}>
              {manual ? '手动调查' : delivery?.live_at ? '正式告警已匹配' : delivery?.test_at ? '测试已匹配，待正式告警' : '待投递'}
            </StatusIndicator></div>
            <div><Box fontWeight="bold">只读查询</Box><StatusIndicator type={metrics?.state === 'ready' ? 'success' : metrics ? 'warning' : 'pending'}>
              {statusMessage(metrics)}</StatusIndicator></div>
            <div><Box fontWeight="bold">复测指标</Box><StatusIndicator type={recoveryReady ? 'success' : recovery ? 'warning' : 'pending'}>
              {recovery ? recovery.ready + '/' + recovery.total + ' 项可比' : '待检查'}</StatusIndicator></div>
          </ColumnLayout>
        </Container>
        {!manual && <Container header={<Header variant="h2" actions={<Copy value={receiver}>复制地址</Copy>}>
          {alertProfile?.name || '告警'}投递</Header>}>
          <SpaceBetween size="m">
            <ProviderGuide provider={alertProfile} />
            <TextField label="Webhook 接收地址" value={receiver} readOnly
              description={configuredBase ? '使用已填写的投递入口。可达性由平台发出测试告警时验证。' : '当前地址用于本机接入。远程平台需要能访问此服务的转发入口。'} />
            <Box color="text-body-secondary">{auth.hint}</Box>
            {binding.token && <SpaceBetween size="xs">
              <TextField label="接入令牌" value={binding.token} readOnly type="password" />
              <Copy value={binding.token}>复制接入令牌</Copy>
            </SpaceBetween>}
            {!binding.token && <Box color="text-body-secondary">接入令牌在创建或重置时显示。遗失后可重置，并更新发送端。</Box>}
            <Button variant="normal" onClick={() => setRotateOpen(true)}>重置接入令牌</Button>
            <div className="code-spread">{[binding.label, ...(binding.extra_labels || [])].map(label => <code key={label}>{label}</code>)}
              {binding.delivery !== 'mapping' && <code>opsdesk_test=true</code>}</div>
            {binding.template && <ExpandableSection headerText="查看转发 JSON 格式">
              <SpaceBetween size="s">
                <pre className="payload-example">{binding.template}</pre>
                <Copy value={binding.test_template}>复制测试 JSON</Copy>
              </SpaceBetween>
            </ExpandableSection>}
            <StatusIndicator type={!received ? 'pending' : verified ? 'success' : 'warning'}>
              {!received ? '等待告警平台实际投递' : receiptCopy[received.validation] ||
                (verified ? '告警已送达并命中接入标签' : '告警已送达，未匹配接入标签')}
            </StatusIndicator>
            {delivery?.event && <Button onClick={() => onDone(delivery.event)}>打开最近匹配的告警</Button>}
          </SpaceBetween>
        </Container>}
        {!manual && <PayloadPreview key={binding.id} binding={binding} />}
        <Container header={<Header variant="h2" actions={<Button loading={busy} onClick={checkMetrics}>
          {metrics ? '重新测试' : '测试只读查询'}</Button>}>数据源访问</Header>}>
          <SpaceBetween size="m">
            <StatusIndicator type={!metrics ? 'pending' : metrics.state === 'ready' ? 'success' : 'warning'}>
              {statusMessage(metrics)}
            </StatusIndicator>
            {metrics?.signal && <Box color="text-body-secondary">已测试 {metrics.signal} · job={binding.job}</Box>}
            {binding.metric_labels?.length > 0 && <div className="code-spread">
              {binding.metric_labels.map((label, index) => <code key={index}>{label}</code>)}
            </div>}
            {metrics?.state === 'denied' && <Alert type="warning" header="查询访问被拒绝"
              action={<Button onClick={() => setShowRequirements(value => !value)}>查看权限要求</Button>}>
              {showRequirements ? '请核对账号、租户和网关对指标查询接口的只读授权。' : '告警可以继续接收。完成授权后，在这里重新测试。'}
            </Alert>}
            {Object.entries(metrics?.checks || {}).map(([key, value]) => <div key={key}>
              <StatusIndicator type={value.state === 'ready' ? 'success' : 'warning'}>{connectorTypes[key].name} ·
                {value.state === 'ready' ? ' 可查询' : ' 待核实'}</StatusIndicator>
              <Box color="text-body-secondary">{value.detail}</Box>
            </div>)}
          </SpaceBetween>
        </Container>
        <Container header={<Header variant="h2">检查服务复测条件</Header>}>
          <Coverage key={binding.id + ':' + boundService?.id} target={{service_id: boundService?.id}} available={Boolean(boundService)}
            dashboard={context.dashboard} pollable={false} onResult={setCoverage} showAlertDelivery={false} />
        </Container>
      </SpaceBetween>,
    },
  ];

  return <SpaceBetween size="l">
    <Header variant="h1" description="配置告警来源、监控主机和智能体的取证权限。">监控接入</Header>
    {error && <Alert type="error" ariaLive="assertive">{error}</Alert>}
    {receiptError && <Alert type="warning">{receiptError}</Alert>}
    <Wizard steps={steps} activeStepIndex={activeStepIndex} onNavigate={event => !busy && onNavigate(event)}
      i18nStrings={i18nStrings} isLoadingNextStep={busy} onCancel={onCancel}
      onSubmit={() => {
        if (ready) onDone(delivery?.event);
        else if (metrics?.state !== 'ready') setError('先检查只读查询。检查失败时可返回修改查询地址或账号。');
        else if (!recoveryReady) setError('先检查服务的复测指标。缺项时可调整服务目录里的字段或补采指标。');
        else setError('已保存接入。收到匹配服务的正式告警后，即可完成核对。');
      }} />
    {rotateOpen && <Modal visible header="重置接入令牌" onDismiss={() => !busy && setRotateOpen(false)}
      footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
        <Button onClick={() => setRotateOpen(false)} disabled={busy}>取消</Button>
        <Button variant="primary" loading={busy} onClick={rotate}>重置并显示新令牌</Button>
      </SpaceBetween></Box>}>
      旧令牌会立即失效。请将新令牌填到告警平台或转发器，随后重新投递测试。
    </Modal>}
  </SpaceBetween>;
}

