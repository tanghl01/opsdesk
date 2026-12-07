import React, {useEffect, useState} from 'react';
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
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Table from '@cloudscape-design/components/table';
import Textarea from '@cloudscape-design/components/textarea';
import Toggle from '@cloudscape-design/components/toggle';
import {api} from './http';
import {newRule, RecoveryFields, recoveryValid, serializeRecovery} from './services';
import KnowledgeImport from './knowledge-import';

const root = '/api/opsdesk/settings';
export const settingsLabels = {
  workspace: '工作区偏好', strategies: '调查策略', templates: '恢复模板', models: '模型连接', knowledge: '知识库',
};
const landingPages = {events: '事件工作台', agent: '智能体', services: '服务目录', monitor: '实时监控', connections: '监控接入'};
const modes = {inherit: '跟随服务器模型设置', rules: '规则取证', connection: '使用指定模型'};
const choices = entries => Object.entries(entries).map(([value, label]) => ({value, label}));
export const entryOptions = (entries = []) => entries.map(item => ({value: item.id, label: item.name}));
const fresh = {
  strategies: () => ({name: '', window: '5m', baseline_offset: '', rounds: 4, batch_size: 3, model_mode: 'inherit',
    model_id: null, builtins: true, custom: true, top_k: 4, min_score: 0}),
  templates: () => ({name: '', description: '', recovery: [newRule()]}),
  models: () => ({name: '', address: '', model: '', auth: 'key', api_key: '', timeout: 22, max_tokens: 1024}),
  knowledge: () => ({name: '', domain: '', body: '', action: '', tags: '', url: '', license: '', service_id: null, environment: '', enabled: true}),
};
const numberFields = {
  workspace: ['refresh_seconds'], strategies: ['rounds', 'batch_size', 'top_k', 'min_score'], models: ['timeout', 'max_tokens'],
};
const texts = {
  workspace: '设置默认打开页面、自动刷新频率和 Grafana 跳转地址。',
  strategies: '给调查设定时间窗、取证预算、模型和知识范围。策略可设为工作区默认，也可绑定到服务。',
  templates: '保存常用的必验指标、通过阈值和最低样本量，在服务目录中应用。',
  models: '管理支持 OpenAI 兼容接口和工具调用的连接。调查策略可以为不同服务选择不同模型。',
  knowledge: '维护排障手册，预览特定服务、环境和策略命中的条目。',
};

function Editor({value, update, children}) {
  const input = (key, label, description, type = 'text') => <FormField label={label} description={description} stretch>
    <Input type={type} value={String(value[key] ?? '')} onChange={({detail}) => update(key, detail.value)} />
  </FormField>;
  const select = (key, label, options, description) => <FormField label={label} description={description} stretch>
    <Select options={options} selectedOption={options.find(item => item.value === value[key]) || null}
      placeholder="请选择" onChange={({detail}) => update(key, detail.selectedOption.value)} />
  </FormField>;
  const area = (key, label, description, rows = 4) => <FormField label={label} description={description} stretch>
    <Textarea value={value[key]} rows={rows} onChange={({detail}) => update(key, detail.value)} />
  </FormField>;
  const toggle = (key, label, description) => <Toggle checked={value[key]} description={description}
    onChange={({detail}) => update(key, detail.checked)}>{label}</Toggle>;
  return children({input, select, area, toggle});
}

const blank = label => ({value: null, label});
const section = (title, children) => <Container header={<Header variant="h2">{title}</Header>}>
  <SpaceBetween size="m">{children}</SpaceBetween>
</Container>;

function SettingsForm({kind, data, draft, update, services, defaultDashboard, team, editing}) {
  const modelOptions = entryOptions(data.models);
  const serviceOptions = services.map(item => ({value: item.id, label: item.name, description: item.environment}));
  return <Editor value={draft} update={update}>{({input, select, area, toggle}) => {
    if (kind === 'workspace') return <>
      {section('界面与刷新', <>
        <ColumnLayout columns={2}>
          {select('landing', '默认打开页面', choices(landingPages), '打开未指定页面的工作区地址时生效。')}
          {input('refresh_seconds', '实时刷新间隔（秒）', '允许 1–60 秒。用于事件工作台和实时监控。', 'number')}
        </ColumnLayout>
        {input('dashboard', 'Grafana 链接（选填）', '留空使用服务器默认地址。当前默认：' + defaultDashboard)}
      </>)}
      {section('调查默认值', select('strategy_id', '默认调查策略',
        [blank('使用系统默认值'), ...entryOptions(data.strategies)],
        '服务指定策略时以服务设置为准，手动调查也可以临时另选。'))}
    </>;
    if (kind === 'strategies') return <>
      {section('时间窗与取证预算', <>
        {input('name', '策略名称')}
        <ColumnLayout columns={2}>
          {input('window', '默认调查窗口', '可填写 45s、5m、1h 等，范围为 15 秒至 24 小时。')}
          {input('baseline_offset', '基线偏移（选填）', '留空使用紧邻故障窗的上一窗口。填写 1h 可与一小时前的等长窗口比较。')}
          {input('rounds', '最大取证轮数', '1–10 轮。已有足够证据或查询用尽后可以结束。', 'number')}
          {input('batch_size', '每轮最多查询', '1–6 项。服务复测所需指标优先采集。', 'number')}
        </ColumnLayout>
      </>)}
      {section('模型决策', <>
        {select('model_mode', '取证模式', choices(modes), '模型在已授权、可用的查询中选择下一步。')}
        {draft.model_mode === 'connection' && select('model_id', '模型连接', modelOptions,
          modelOptions.length ? '通过模型连接页维护地址和鉴权。' : '请先到模型连接页保存一条连接。')}
      </>)}
      {section('知识检索', <>
        <ColumnLayout columns={2}>
          {toggle('builtins', '检索内置手册', '覆盖 HTTP、Kubernetes、数据库、推理等运维领域。')}
          {toggle('custom', '检索自建手册', '遵守条目的服务和环境范围。')}
        </ColumnLayout>
        <ColumnLayout columns={2}>
          {input('top_k', '最多返回条数', '1–10 条。模型每条读取最多 1,200 个正文字符。', 'number')}
          {input('min_score', '最低关键词相关分', '0 保留所有正分命中。提高阈值可减少弱相关条目。', 'number')}
        </ColumnLayout>
      </>)}
    </>;
    if (kind === 'templates') return <>
      {section('模板信息', <>
        {input('name', '模板名称')}
        {area('description', '适用范围（选填）', '例如写明适用的服务类型和复测口径。', 2)}
      </>)}
      <RecoveryFields options={data.recovery_options.map(row => ({...row, value: row.probe, label: row.title}))}
        rules={draft.recovery} update={value => update('recovery', value)} />
    </>;
    if (kind === 'models') return <>
      {section('接口与鉴权', <>
        {input('name', '连接名称')}
        {input('address', 'API 基址', '填写 OpenAI 兼容基址，例如 https://api.example.com/v1。')}
        {input('model', '模型标识', '填写服务端实际接受的模型名。')}
        {select('auth', '鉴权方式', choices({key: 'API Key', none: '无需鉴权'}))}
        {draft.auth === 'key' && input('api_key', 'API Key', draft.has_key ?
          '已保存密钥。地址不变时可留空，填写新值会替换原密钥。' : '保存时加密写入本机，保存后页面只显示是否已配置。', 'password')}
      </>)}
      {section('调用参数', <ColumnLayout columns={2}>
        {input('timeout', '单次超时（秒）', '3–90 秒。模型不可用时调查按规则继续。', 'number')}
        {input('max_tokens', '最大输出 Token', '256–8192。用于限制单次结构化输出的长度。', 'number')}
      </ColumnLayout>)}
    </>;
    return <>
      {section('索引与可见范围', <>
        {input('name', '手册标题')}
        <ColumnLayout columns={2}>
          {select('domain', '排障领域', data.domains.map(item => ({value: item.id, label: item.title})),
            '决定命中这篇手册后优先检查哪类监控。')}
          {input('tags', '关键词与别名（选填）', '用空格分隔告警名、指标别名、错误码和团队惯用名称。')}
          {team && editing ? <FormField label="限定服务"><Input
            value={services.find(service => service.id === draft.service_id)?.name || draft.service_id} readOnly />
          </FormField> : select('service_id', '限定服务', [...(team ? [] : [blank('全部服务')]), ...serviceOptions],
            '选定服务后，仅对该服务的调查生效。')}
          {team ? <FormField label="环境" description="根据服务目录确定。"><Input value={draft.environment} readOnly />
          </FormField> : input('environment', '限定环境（选填）', '使用服务目录里的环境名称，例如生产。留空表示全部环境。')}
        </ColumnLayout>
        {toggle('enabled', '参与调查检索', '关闭后仍保留手册和配置。')}
      </>)}
      {section('手册内容', <>
        <FormField label="导入纯文本（选填）" description="支持 UTF-8 编码的 .md 或 .txt。文件内容导入正文后仍可编辑。">
          <input aria-label="导入手册正文" type="file" accept=".txt,.md,text/plain,text/markdown" onChange={async event => {
            const file = event.currentTarget.files?.[0];
            if (!file) return;
            const content = await file.text();
            update('body', content);
            if (!draft.name) update('name', file.name.replace(/\.[^.]+$/, ''));
          }} />
        </FormField>
        {area('body', '排查正文', '写明适用条件、需要核对的信号和判断依据。最多 8,000 字。', 7)}
        {area('action', '处置建议（选填）', '写明下一步和验证方式。相关异常得到证据支持后，调查报告可引用。')}
        {input('url', '来源链接（选填）', '可以填写内部文档或维护手册的 HTTP(S) 链接。系统只记录链接。')}
        {input('license', '许可证（选填）', '导入的开源手册可在这里记录许可证。')}
      </>)}
    </>;
  }}</Editor>;
}

export function RunbookResults({matches}) {
  return <SpaceBetween size="s">{matches.map(item => <ExpandableSection key={item.id}
    headerText={[item.title, item.id, item.score != null ? '相关分 ' + item.score : '基础排查参考'].join(' · ')}>
    <SpaceBetween size="s">
      <div style={{whiteSpace: 'pre-wrap', overflowWrap: 'anywhere'}}>{item.body}</div>
      {item.action && <Box>{item.action}</Box>}
      {item.source && <Box color="text-body-secondary">来源 {item.source}</Box>}
      {item.license && <Box color="text-body-secondary">许可证 {item.license}</Box>}
      {item.adaptation && <Box color="text-body-secondary">{item.adaptation}
        {item.license_url && <> <Link href={item.license_url} external>查看授权条款</Link></>}
      </Box>}
      {item.url && <Link href={item.url} external>打开手册来源</Link>}
    </SpaceBetween>
  </ExpandableSection>)}</SpaceBetween>;
}

function KnowledgeSearch({services, strategies, team, request}) {
  const [form, setForm] = useState({question: '', service_id: null, environment: '', strategy_id: null});
  const [matches, setMatches] = useState(null);
  const [strategy, setStrategy] = useState('');
  const [scope, setScope] = useState(null);
  const [onlyCustom, setOnlyCustom] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  async function search(event) {
    event.preventDefault();
    if (busy || !form.question.trim() || (team && !form.service_id)) return;
    setBusy(true); setError(''); setMatches(null);
    try {
      const result = await request((team ? '/api/team/settings' : root) + '/knowledge/search', {
        body: team ? {service_id: form.service_id, question: form.question} : form});
      setMatches(result.matches); setStrategy(result.strategy || '系统默认'); setScope(result.scope);
    } catch (e) {setError(e.message);}
    finally {setBusy(false);}
  }
  const service = services.find(item => item.id === form.service_id);
  const shown = onlyCustom ? matches?.filter(item => item.id.startsWith('KB:')) : matches;
  return <form onSubmit={search}>{section('预览实际检索', <Editor value={form} update={(key, value) => {
    setForm(previous => ({...previous, [key]: value, ...(key === 'service_id' ? {environment: ''} : {})}));
    setMatches(null); setError('');
  }}>{({input, select}) => <>
    {input('question', '调查问题', '使用值班时会收到的告警标题或故障描述。')}
    <ColumnLayout columns={team ? 2 : 3}>
      {select('service_id', '以服务范围检索', [...(team ? [] : [blank('无服务范围')]), ...services.map(item =>
        ({value: item.id, label: item.name, description: item.environment}))])}
      {service ? <FormField label="检索环境" description="从服务目录自动带入。">
        <Input value={service.environment} readOnly />
      </FormField> : !team && input('environment', '检索环境（选填）', '未选择服务时，可只按环境检索。')}
      {!team && select('strategy_id', '应用策略', [blank('沿用服务或工作区策略'), ...entryOptions(strategies)])}
    </ColumnLayout>
    <Button formAction="submit" disabled={!form.question.trim() || (team && !form.service_id)} loading={busy}>检索</Button>
    {error && <Alert type="error">{error}</Alert>}
    {matches && <>
      <Box>{[scope?.service || '无指定服务', scope?.environment || '无指定环境',
        '策略 ' + strategy, '命中 ' + matches.length + ' 条'].join(' · ')}</Box>
      <Toggle checked={onlyCustom} onChange={({detail}) => setOnlyCustom(detail.checked)}>仅显示自建手册</Toggle>
      {shown.length ? <RunbookResults matches={shown} /> :
        <Box color="text-body-secondary">{onlyCustom ? '该范围未命中自建手册。' : '该范围未命中手册。'}</Box>}
    </>}
  </>}</Editor>)}</form>;
}

function summary(kind, item, data, services) {
  if (kind === 'strategies') return item.window + ' · 最多 ' + item.rounds + ' 轮 × ' + item.batch_size + ' 查询 · ' + modes[item.model_mode];
  if (kind === 'templates') return item.recovery.length + ' 项必验指标' + (item.description ? ' · ' + item.description : '');
  if (kind === 'models') return item.model + ' · ' + (item.has_key ? '已配置密钥' : '无鉴权');
  return [data.domains.find(domain => domain.id === item.domain)?.title,
    services.find(service => service.id === item.service_id)?.name || '全部服务', item.environment || '全部环境',
    item.enabled ? '已启用' : '已停用'].join(' · ');
}

export default function Settings({kind, onSaved, defaultDashboard, team = false, teamRequest, authenticated}) {
  const [data, setData] = useState(null);
  const [importing, setImporting] = useState(false);
  const [services, setServices] = useState([]);
  const [draft, setDraft] = useState(null);
  const [editing, setEditing] = useState(null);
  const [viewer, setViewer] = useState(null);
  const [filter, setFilter] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [status, setStatus] = useState('');
  const workspace = kind === 'workspace';
  const request = team ? teamRequest : api;
  const requestRoot = team ? '/api/team/settings' : root;
  const editableServices = team ? services.filter(service => service.knowledge_edit) : services;
  const canEdit = item => !team || editableServices.some(service => service.id === item.service_id);
  const canCreate = !team || editableServices.length > 0;
  useEffect(() => {
    setData(null);
    setServices([]);
    setDraft(null);
    setViewer(null);
    setImporting(false);
    setError('');
    if (team && !authenticated) return undefined;
    let active = true;
    const requests = team ? [request(requestRoot)] : [api(root), api('/api/opsdesk/services')];
    Promise.all(requests).then(([settings, catalog]) => {
      if (!active) return;
      setData(settings); setServices(team ? settings.services : catalog.services);
      if (workspace) setDraft(settings.workspace);
    }).catch(e => {if (active) setError(e.message);});
    return () => {active = false;};
  }, [workspace, team, request, authenticated, requestRoot]);

  function begin(item, copy = false) {
    if (item && !canEdit(item)) {
      setViewer(item);
      return;
    }
    setEditing(copy ? null : item?.id);
    if (item) {
      const {id, has_key, revision, ...fields} = item;
      setDraft({...fields, ...(copy ? {name: item.name + '（副本）'} : {has_key}),
        ...(team && !copy ? {revision} : {}), ...(kind === 'models' ? {api_key: ''} : {})});
    } else setDraft(fresh[kind]());
    setError(''); setStatus('');
  }

  async function save(event) {
    event.preventDefault();
    if (busy) return;
    const {has_key, ...body} = draft;
    for (const key of numberFields[kind] || []) {
      if (String(body[key]).trim() === '') {setError('请填写所有数值设置。'); return;}
      body[key] = Number(body[key]);
    }
    if (kind === 'strategies' && body.model_mode !== 'connection') body.model_id = null;
    if (kind === 'templates') body.recovery = serializeRecovery(body.recovery);
    setError(''); setBusy(true);
    try {
      const result = await request(requestRoot + '/' + kind + (editing ? '/' + editing : ''), {body});
      const saved = {...data, [kind]: workspace ? result :
        editing ? data[kind].map(item => item.id === editing ? result : item) : [...data[kind], result]};
      setData(saved);
      setDraft(workspace ? result : null);
      if (onSaved) onSaved(saved);
      setStatus('配置已保存。');
    } catch (e) {setError(e.message);}
    finally {setBusy(false);}
  }

  async function test(item) {
    setError(''); setStatus(''); setBusy(true);
    try {
      await api(root + '/models/' + item.id + '/test', {body: {}});
      setStatus(item.name + ' 已通过连接和工具调用测试。');
    } catch (e) {setError(e.message);}
    finally {setBusy(false);}
  }

  const allowed = draft && (workspace || draft.name.trim()) && {
    strategies: draft.model_mode !== 'connection' || draft.model_id,
    templates: kind !== 'templates' || recoveryValid(draft.recovery),
    models: draft.address?.trim() && draft.model?.trim(),
    knowledge: draft.domain && draft.body?.trim() && (!team || editableServices.some(service => service.id === draft.service_id)),
    workspace: true,
  }[kind];
  const warnings = <>
    {error && <Alert type="error" dismissible onDismiss={() => setError('')}>{error}</Alert>}
    {status && <Alert type="success" dismissible onDismiss={() => setStatus('')}>{status}</Alert>}
  </>;
  if (team && !authenticated) return <Alert type="info">连接公司账号后可查看授权的知识库。</Alert>;
  if (!data) return <>{warnings}{!error && <StatusIndicator type="loading">读取配置</StatusIndicator>}</>;
  if (importing) return <KnowledgeImport domains={data.domains} services={editableServices} request={request} scopeRequired={team}
    onCancel={() => setImporting(false)}
    onImported={({created, skipped}) => {
      setData(previous => ({...previous, knowledge: [...previous.knowledge, ...created]}));
      setFilter(''); setImporting(false);
      setStatus('已导入 ' + created.length + ' 篇，跳过 ' + skipped.length + ' 篇重复手册。');
    }} />;
  if (draft) return <form onSubmit={save}><SpaceBetween size="l">
    <Header variant="h1" description={texts[kind]}>{workspace ? settingsLabels[kind] :
      (editing ? '编辑' : '新增') + ({strategies: '调查策略', templates: '恢复模板', models: '模型连接', knowledge: '手册'}[kind])}</Header>
    {warnings}
    <SettingsForm kind={kind} data={data} services={editableServices} draft={draft} defaultDashboard={defaultDashboard}
      team={team} editing={editing} update={(key, value) => setDraft(previous => ({...previous, [key]: value,
        ...(team && key === 'service_id' ? {environment: editableServices.find(item => item.id === value)?.environment || ''} : {}),
      }))} />
    <SpaceBetween direction="horizontal" size="s">
      {!workspace && <Button formAction="none" onClick={() => {setDraft(null); setError('');}}>取消</Button>}
      <Button variant="primary" formAction="submit" loading={busy} disabled={!allowed}>保存配置</Button>
    </SpaceBetween>
  </SpaceBetween></form>;

  const entries = data[kind].filter(item => (item.name + ' ' + summary(kind, item, data, services)).toLowerCase().includes(filter.trim().toLowerCase()));
  return <SpaceBetween size="l">
    <Header variant="h1" description={kind === 'knowledge' ?
      texts[kind] + ' · 已索引 ' + data.builtin_count + ' 条内置知识' : texts[kind]}
      actions={kind === 'knowledge' && canCreate ? <SpaceBetween size="s" direction="horizontal">
        <Button onClick={() => begin(null)}>新增手册</Button>
        <Button variant="primary" onClick={() => {setError(''); setStatus(''); setImporting(true);}}>批量导入</Button>
      </SpaceBetween> : kind !== 'knowledge' ? <Button variant="primary" onClick={() => begin(null)}>新增配置</Button> : undefined}>
      {team ? '团队知识库' : settingsLabels[kind]}
    </Header>
    {warnings}
    {team && !canCreate && <Alert type="info">当前账号可检索和查看获授权的手册。新增、导入和停用由服务的知识库维护组操作。</Alert>}
    {viewer && <Modal visible header={viewer.name} onDismiss={() => setViewer(null)}>
      <RunbookResults matches={[{...viewer, title: viewer.name}]} />
    </Modal>}
    <Table items={entries} header={<Header variant="h2" counter={'(' + data[kind].length + ')'}>
      {kind === 'knowledge' ? '自建手册' : '已保存的配置'}
    </Header>}
      filter={data[kind].length > 0 && <Input ariaLabel="筛选配置" placeholder="按名称或配置摘要筛选" value={filter}
        onChange={({detail}) => setFilter(detail.value)} />}
      empty={<Box textAlign="center">{filter ? '没有匹配的配置' : '暂无已保存的配置'}</Box>}
      columnDefinitions={[
        {id: 'name', header: '名称', cell: item => <Link onFollow={event => {event.preventDefault(); begin(item);}} href="#">{item.name}</Link>},
        {id: 'detail', header: '当前设置', cell: item => summary(kind, item, data, services)},
        {id: 'actions', header: '操作', cell: item => canEdit(item) ? <SpaceBetween direction="horizontal" size="xs">
          <Button variant="link" disabled={busy} onClick={() => begin(item)}>编辑</Button>
          {kind === 'models' ? <Button variant="link" disabled={busy} onClick={() => test(item)}>测试连接</Button> :
            <Button variant="link" onClick={() => begin(item, true)}>复制</Button>}
        </SpaceBetween> : <Button variant="link" onClick={() => begin(item)}>查看</Button>},
      ]} />
    {kind === 'knowledge' && <KnowledgeSearch services={services} strategies={data.strategies} team={team} request={request} />}
  </SpaceBetween>;
}
