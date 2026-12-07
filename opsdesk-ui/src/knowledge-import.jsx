import React, {useState} from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Container from '@cloudscape-design/components/container';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import FileUpload from '@cloudscape-design/components/file-upload';
import FormField from '@cloudscape-design/components/form-field';
import Header from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Table from '@cloudscape-design/components/table';
import Toggle from '@cloudscape-design/components/toggle';
import {api} from './http';

const endpoint = '/api/opsdesk/settings/knowledge/import';
const initialScope = {domain: '', service_id: null, environment: '', enabled: true, license: ''};
const fileLabels = {
  uploadButtonText: () => '选择 Markdown 文件',
  dropzoneText: () => '拖动 Markdown 文件到这里',
  removeFileAriaLabel: index => '移除文件 ' + (index + 1),
  limitShowFewer: '收起文件',
  limitShowMore: '展开文件',
  errorIconAriaLabel: '错误',
  warningIconAriaLabel: '警告',
};

function Field({label, value, change, description}) {
  return <FormField label={label} description={description} stretch>
    <Input value={value} onChange={({detail}) => change(detail.value)} />
  </FormField>;
}

function Choice({label, options, value, change, description}) {
  return <FormField label={label} description={description} stretch>
    <Select options={options} selectedOption={options.find(item => item.value === value) || null}
      placeholder="请选择" onChange={({detail}) => change(detail.selectedOption.value)} />
  </FormField>;
}

function ScopeFields({scope, update, domains, services, scopeRequired}) {
  return <SpaceBetween size="m">
    <ColumnLayout columns={2}>
      <Choice label="排障领域" options={domains.map(item => ({value: item.id, label: item.title}))}
        value={scope.domain} change={value => update({domain: value})} />
      <Choice label="限定服务" options={[...(scopeRequired ? [] : [{value: null, label: '全部服务'}]),
        ...services.map(item => ({value: item.id, label: item.name, description: item.environment}))]}
        value={scope.service_id} change={value => update({service_id: value,
          environment: services.find(item => item.id === value)?.environment || ''})} />
      {scopeRequired ? <FormField label="环境" description="根据服务目录确定。">
        <Input value={scope.environment} readOnly />
      </FormField> : <Field label="限定环境（选填）" value={scope.environment} change={value => update({environment: value})}
        description="留空表示所有环境。限定服务时可填写该服务在目录中的环境。" />}
      <Field label="许可证（选填）" value={scope.license} change={value => update({license: value})}
        description="例如 Apache-2.0。随条目保存和展示。" />
    </ColumnLayout>
    <Toggle checked={scope.enabled} onChange={({detail}) => update({enabled: detail.checked})}>
      导入后参与调查检索
    </Toggle>
  </SpaceBetween>;
}

function documentFor(row, defaults, sourceBase, overrides) {
  const base = sourceBase.trim().replace(/\/+$/, '');
  return {...defaults, name: row.name, body: row.body, tags: row.filename.replace(/\.[^.]+$/, ''), url: base ?
    base + '/' + encodeURIComponent(row.filename) : '', ...overrides[row.key]};
}

export default function KnowledgeImport({domains, services, onCancel, onImported, request = api, scopeRequired = false}) {
  const importEndpoint = scopeRequired ? '/api/team/settings/knowledge/import' : endpoint;
  const [files, setFiles] = useState([]);
  const [rows, setRows] = useState([]);
  const [selected, setSelected] = useState([]);
  const [scope, setScope] = useState(initialScope);
  const [sourceBase, setSourceBase] = useState('');
  const [overrides, setOverrides] = useState({});
  const [editing, setEditing] = useState(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const getDocument = row => documentFor(row, scope, sourceBase, overrides);
  const chosen = selected.map(getDocument);
  const invalid = chosen.find(item => {
    const service = services.find(service => service.id === item.service_id);
    return !item.name.trim() || !item.domain || (scopeRequired && !service) || (service && item.environment.trim() &&
      item.environment.trim().toLowerCase() !== service.environment.trim().toLowerCase());
  });

  async function preview() {
    setError(''); setBusy(true);
    setRows([]); setSelected([]); setOverrides({}); setEditing(null);
    try {
      if (files.length > 40) throw new Error('每批最多选择 40 个文件。');
      const inputs = await Promise.all(files.map(async file => {
        if (file.size > 65_536) throw new Error(file.name + ' 超过 64 KiB。');
        try {
          const contents = new TextDecoder('utf-8', {fatal: true}).decode(await file.arrayBuffer());
          return {filename: file.name, text: contents};
        } catch {
          throw new Error(file.name + ' 不是有效的 UTF-8 文本。');
        }
      }));
      const result = await request(importEndpoint + '/preview', {body: {files: inputs}});
      const entries = result.files.map((item, index) => ({...item, key: String(index)}));
      setRows(entries);
      setSelected(entries.filter(item => !item.error));
    } catch (e) {setError(e.message);}
    finally {setBusy(false);}
  }

  async function importSelected() {
    if (busy || !chosen.length || invalid) return;
    setError(''); setBusy(true);
    try {
      const result = await request(importEndpoint, {body: {documents: chosen}});
      onImported(result);
    } catch (e) {setError(e.message);}
    finally {setBusy(false);}
  }

  const sheet = editing && getDocument(editing);
  function changeOverride(fields) {
    setOverrides(current => ({...current, [editing.key]: {...current[editing.key], ...fields}}));
  }

  return <SpaceBetween size="l">
    <Header variant="h1" description="一次选择多篇 Markdown。先核对文件和使用范围，再导入选中的条目。">
      批量导入 Markdown
    </Header>
    {error && <Alert type="error">{error}</Alert>}
    <Container header={<Header variant="h2">选择文件</Header>}>
      <SpaceBetween size="m">
        <FormField label="Markdown 手册">
          <FileUpload multiple accept=".md,.markdown,text/markdown" value={files} tokenLimit={5}
            i18nStrings={fileLabels} constraintText="UTF-8 编码，每批最多 40 篇，每篇正文最多 8,000 字符。"
            onChange={({detail}) => {
              if (busy) return;
              setFiles(detail.value); setRows([]); setSelected([]); setEditing(null); setOverrides({}); setError('');
            }} />
        </FormField>
        <Button disabled={!files.length} loading={busy && !rows.length} onClick={preview}>解析预览</Button>
      </SpaceBetween>
    </Container>
    {rows.length > 0 && <>
      <Container header={<Header variant="h2" description="此处的范围默认用于所选文件。可在列表里为个别文件单独配置。">
        批次默认范围
      </Header>}>
        <SpaceBetween size="m">
          <ScopeFields scope={scope} update={fields => setScope({...scope, ...fields})} domains={domains} services={services}
            scopeRequired={scopeRequired} />
          <Field label="原文目录地址（选填）" value={sourceBase} change={setSourceBase}
            description="填写原文所在目录的 HTTP(S) 链接。每篇的来源链接会拼接其文件名，也可逐篇修改。" />
        </SpaceBetween>
      </Container>
      <Table trackBy="key" items={rows} selectedItems={selected} selectionType="multi"
        ariaLabels={{selectionGroupLabel: '选择待导入手册', allItemsSelectionLabel: () => '选中所有可导入文件',
          itemSelectionLabel: (_, item) => '选择 ' + item.filename}}
        onSelectionChange={({detail}) => setSelected(detail.selectedItems)}
        isItemDisabled={item => Boolean(item.error)}
        header={<Header variant="h2" counter={'(' + selected.length + '/' + rows.length + ')'}>待导入手册</Header>}
        columnDefinitions={[
          {id: 'file', header: '文件与标题', cell: item => <div><Box fontWeight="bold">{item.name || item.filename}</Box>
            {item.name && <Box color="text-body-secondary">{item.filename}</Box>}</div>},
          {id: 'scope', header: '检索范围', cell: item => {
            if (item.error) return <Box color="text-status-error">{item.error}</Box>;
            const doc = getDocument(item);
            return [services.find(service => service.id === doc.service_id)?.name || (scopeRequired ? '待选服务' : '全部服务'),
              doc.environment || (scopeRequired ? '待确定环境' : '全部环境'), doc.enabled ? '启用' : '停用'].join(' · ');
          }},
          {id: 'edit', header: '操作', cell: item => !item.error &&
            <Button variant="link" onClick={() => setEditing(item)}>查看并配置</Button>},
        ]} />
      {sheet && <Container header={<Header variant="h2" description={editing.filename}
        actions={<Button onClick={() => setEditing(null)}>收起详情</Button>}>单篇详情</Header>}>
        <SpaceBetween size="m">
          <Field label="手册标题" value={sheet.name} change={value => changeOverride({name: value})} />
          <Field label="检索关键词" value={sheet.tags} change={value => changeOverride({tags: value})}
            description="默认使用文件名作为告警别名，也可以补充内部常用词。" />
          <ScopeFields scope={sheet} update={changeOverride} domains={domains} services={services} scopeRequired={scopeRequired} />
          <Field label="原文链接" value={sheet.url} change={value => changeOverride({url: value})} />
          <ExpandableSection headerText="预览手册正文">
            <Box><div style={{whiteSpace: 'pre-wrap', overflowWrap: 'anywhere'}}>{sheet.body}</div></Box>
          </ExpandableSection>
          {overrides[editing.key] && <Button onClick={() => setOverrides(current => {
            const next = {...current}; delete next[editing.key]; return next;
          })}>恢复批次默认</Button>}
        </SpaceBetween>
      </Container>}
      {invalid && <Alert type="warning">{scopeRequired ? '请为每篇所选手册填写标题和排障领域，并选择可维护的服务。' :
        '请为所选手册填写标题和排障领域，并核对限定环境与服务是否一致。'}</Alert>}
      <Box color="text-body-secondary">同一来源和检索范围的手册会自动跳过，已有条目可在知识库中编辑。</Box>
    </>}
    <SpaceBetween direction="horizontal" size="s">
      <Button onClick={onCancel} disabled={busy}>取消</Button>
      <Button variant="primary" onClick={importSelected} disabled={!chosen.length || Boolean(invalid)}
        loading={busy && rows.length > 0}>导入所选手册</Button>
    </SpaceBetween>
  </SpaceBetween>;
}
