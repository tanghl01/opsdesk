import React, {useState} from 'react';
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
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Textarea from '@cloudscape-design/components/textarea';
import {api} from './http';

export const mappingDefaults = {
  events: '', name: '/labels/alertname', status: '/status', opened: '/started_at', closed: '',
  identity: '/event_id', test: '/labels/opsdesk_test', labels: {}, firing_values: '', resolved_values: '',
};
const formats = [
  {label: '平台原始告警', value: 'native'},
  {label: '统一 JSON / 转发器', value: 'template'},
  {label: '自定义原始字段映射', value: 'mapping'},
];
export const authentication = [
  {label: 'Bearer 令牌', value: 'bearer', hint: 'Authorization: Bearer <接入令牌>'},
  {label: '自定义请求头', value: 'header', hint: 'X-OpsDesk-Token: <接入令牌>'},
  {label: 'Basic 账号密码', value: 'basic', hint: '用户名 opsdesk，密码为接入令牌'},
];

export const receiptCopy = {
  format: '请求已送达 · 正文与接收格式不匹配',
  scope: '已识别告警 · 服务匹配条件未满足',
  fields: '服务已匹配 · 状态或首次触发时间缺失',
  accepted: '告警已送达 · 服务匹配和事件字段通过',
};

export function ProviderGuide({provider}) {
  return <SpaceBetween size="xs">
    <Box fontWeight="semibold">{provider.setup}</Box>
    <Box color="text-body-secondary">{provider.instruction}</Box>
    {provider.docs && <Link href={provider.docs} target="_blank" external>平台官方配置说明</Link>}
  </SpaceBetween>;
}

export function DeliveryFields({provider, config, onChange, basePlaceholder}) {
  const selected = config.delivery === 'auto' ? provider.format : config.delivery;
  const allowed = formats.filter(item => item.value !== 'native' || provider.format === 'native');
  const auth = authentication.find(item => item.value === config.webhook_auth);
  const entries = [config.label, ...config.extraLabelText.split('\n')].map(line => line.split('=')[0].trim());
  const matchKeys = [...new Set(entries.filter(key => /^[A-Za-z_][A-Za-z0-9_.-]*$/.test(key)))];
  const update = (key, next) => onChange({...config, [key]: next});
  const mapping = config.mapping;
  const fields = [
    ['events', '事件数组位置（单条或顶层数组可留空）', '/data/events'],
    ['name', '告警名称路径', '/event/name'],
    ['identity', '事件标识路径', '/event/id'],
    ['status', '状态路径', '/event/state'],
    ['opened', '首次触发时间路径', '/event/createdAt'],
    ['closed', '恢复时间路径（选填）', '/event/closedAt'],
    ['firing_values', '触发状态值（选填，逗号分隔）', 'PROBLEM,TRIGGER'],
    ['resolved_values', '恢复状态值（选填，逗号分隔）', 'OK,RECOVERY'],
  ];
  return <Container header={<Header variant="h2">告警接收方式</Header>}>
    <SpaceBetween size="m">
      <ProviderGuide provider={provider} />
      <ColumnLayout columns={2}>
        <FormField label="请求体格式"><Select options={allowed}
          selectedOption={allowed.find(item => item.value === selected)}
          onChange={({detail}) => update('delivery', detail.selectedOption.value)} /></FormField>
        <FormField label="发送方认证" description={auth.hint}><Select options={authentication}
          selectedOption={auth} onChange={({detail}) => update('webhook_auth', detail.selectedOption.value)} /></FormField>
      </ColumnLayout>
      <FormField label="发送方可访问的接收基址（选填）"
        description="外部平台可用公司已部署的 HTTPS 网关或转发器地址。留空沿用服务器入口。">
        <Input value={config.webhook_base} placeholder={basePlaceholder}
          onChange={({detail}) => update('webhook_base', detail.value)} />
      </FormField>
      <FormField label="附加告警匹配条件（选填）" description="每行一项，必须与主匹配标签同时满足。">
        <Textarea value={config.extraLabelText} rows={2} placeholder={'environment=prod\ncluster=shanghai'}
          onChange={({detail}) => update('extraLabelText', detail.value)} />
      </FormField>
      {selected === 'mapping' && <ExpandableSection defaultExpanded headerText="原始字段映射">
        <SpaceBetween size="m">
          <Box color="text-body-secondary">填字段在 JSON 中的位置。除了事件数组位置，其余路径都相对于单条告警。时间支持带时区的 ISO 8601、Unix 秒和毫秒。</Box>
          <ColumnLayout columns={2}>
            {fields.map(([key, label, placeholder]) => <FormField key={key} label={label}>
              <Input value={mapping[key]} placeholder={placeholder}
                onChange={({detail}) => update('mapping', {...mapping, [key]: detail.value})} />
            </FormField>)}
            {matchKeys.map(key => <FormField key={key} label={key + ' 的来源字段'}>
              <Input value={mapping.labels[key] ?? '/labels/' + key}
                onChange={({detail}) => update('mapping', {...mapping, labels: {...mapping.labels, [key]: detail.value}})} />
            </FormField>)}
          </ColumnLayout>
        </SpaceBetween>
      </ExpandableSection>}
    </SpaceBetween>
  </Container>;
}

export function PayloadPreview({binding}) {
  const [body, setBody] = useState('');
  const [result, setResult] = useState(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  async function inspect() {
    setBusy(true);
    setError('');
    setResult(null);
    try { setResult(await api('/api/opsdesk/bindings/' + binding.id + '/preview', {body: {payload: body}})); }
    catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }
  const previewStates = {accepted: '解析通过', scope: '服务标签不匹配', fields: '缺告警状态或首次触发时间', format: '未解析出告警'};
  return <ExpandableSection variant="container" headerText="用请求样本验证字段">
    <SpaceBetween size="m">
      <FormField label="告警请求体 JSON" description="验证解析和服务范围。正式投递以告警平台发送后的接收记录为准。">
        <Textarea value={body} rows={7} placeholder="粘贴告警平台或转发器的实际请求体"
          onChange={({detail}) => {setBody(detail.value); setResult(null);}} />
      </FormField>
      <SpaceBetween size="xs" direction="horizontal">
        {binding.delivery !== 'mapping' && <Button onClick={() => {setBody(binding.sample); setResult(null);}}>载入格式样本</Button>}
        <Button variant="primary" loading={busy} disabled={!body.trim()} onClick={inspect}>预览解析</Button>
      </SpaceBetween>
      {error && <Alert type="error">{error}</Alert>}
      {result && <Alert type={result.state === 'accepted' ? 'success' : 'warning'} header={previewStates[result.state]}>
        <SpaceBetween size="xs">
          <div>读取 {result.events} 条，服务匹配 {result.matched} 条，字段通过 {result.qualified} 条。</div>
          {result.examples.map((event, index) => <div key={index}>
            <strong>{event.title || '无名称'}</strong> · {event.status || '无状态'} · {event.identity || '无事件标识'}
            <div>首次触发 {event.started != null ? new Date(event.started * 1000).toLocaleString('zh-CN') : '缺少有效时间'}</div>
            <div>{Object.entries(event.labels).map(([key, value]) => key + '=' + (value || '缺字段')).join('，')}</div>
          </div>)}
        </SpaceBetween>
      </Alert>}
    </SpaceBetween>
  </ExpandableSection>;
}
