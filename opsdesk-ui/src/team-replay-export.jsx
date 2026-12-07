import React, {useState} from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Container from '@cloudscape-design/components/container';
import FormField from '@cloudscape-design/components/form-field';
import Header from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import Modal from '@cloudscape-design/components/modal';
import Multiselect from '@cloudscape-design/components/multiselect';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Textarea from '@cloudscape-design/components/textarea';
import {downloadJson} from './http';

const profiles = [
  {value: 'http', label: '接口与网关'},
  {value: 'inference', label: '模型推理'},
  {value: 'platform', label: '主机与容器'},
  {value: 'data', label: '数据库、缓存与队列'},
];
const outcomes = [
  {value: 'recovered', label: '已恢复'},
  {value: 'not_recovered', label: '仍异常'},
  {value: 'insufficient', label: '证据不足'},
];

export default function TeamReplayExport({event, teamRequest}) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [bundle, setBundle] = useState(null);
  const [profile, setProfile] = useState(profiles[0]);
  const [layers, setLayers] = useState([]);
  const [outcome, setOutcome] = useState(null);
  const [failed, setFailed] = useState([]);
  const [pending, setPending] = useState([]);
  const [caseId, setCaseId] = useState('');
  const [question, setQuestion] = useState('');
  const rules = event.replay_requirements.map(rule => ({value: rule.probe, label: rule.title}));
  const valid = /^[a-zA-Z0-9][a-zA-Z0-9_-]{1,63}$/.test(caseId) && question.trim() &&
    question.length <= 600 && outcome &&
    (outcome.value === 'recovered' || (outcome.value === 'insufficient' ? pending.length : failed.length));

  async function generate() {
    setError('');
    setBusy(true);
    try {
      const result = await teamRequest('/api/team/events/' + event.id + '/replay-export', {body: {
        case_id: caseId, question, profile: profile.value, expected: outcome.value,
        expected_layers: layers.map(item => item.value), expected_failed: failed.map(item => item.value),
        expected_pending: pending.map(item => item.value),
      }});
      setBundle(result);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
    }
  }

  return <Container header={<Header variant="h2" actions={<Button onClick={() => {
    setError(''); setBundle(null); setOpen(true);
  }}>采集回放样本</Button>}>试点验收</Header>}>
    <Box color="text-body-secondary">用已保存的三个窗口重新取数，生成独立的脱敏回放文件。</Box>
    {open && <Modal visible onDismiss={() => {if (!busy) setOpen(false);}} header="采集试点样本"
      footer={<Box float="right"><SpaceBetween direction="horizontal" size="s">
        <Button disabled={busy} onClick={() => setOpen(false)}>{bundle ? '完成' : '取消'}</Button>
        {!bundle && <Button variant="primary" loading={busy} disabled={!valid} onClick={generate}>生成回放样本</Button>}
      </SpaceBetween></Box>}>
      <SpaceBetween size="m">
        {error && <Alert type="error">{error}</Alert>}
        {bundle ? <>
          <Alert type="success">样本已生成。把两个文件放在同一目录，可用验收命令读取清单。</Alert>
          <SpaceBetween direction="horizontal" size="s">
            <Button onClick={() => downloadJson(bundle.filename, bundle.replay)}>下载回放数据</Button>
            <Button onClick={() => downloadJson(bundle.filename.replace(/\.json$/, '-manifest.json'), bundle.manifest)}>下载清单</Button>
          </SpaceBetween>
        </> : <>
          <FormField label="样本编号" description="用字母、数字、短横线或下划线，不填内部工单号。">
            <Input value={caseId} onChange={({detail}) => setCaseId(detail.value)} disabled={busy}/>
          </FormField>
          <FormField label="脱敏后的调查问题" description="描述观察到的故障，去掉真实服务名、域名、实例和人员信息。">
            <Textarea value={question} onChange={({detail}) => setQuestion(detail.value)} disabled={busy}/>
          </FormField>
          <FormField label="采样范围" description="同时采集本服务的必验指标和样本数。">
            <Select options={profiles} selectedOption={profile} disabled={busy}
              onChange={({detail}) => setProfile(detail.selectedOption)}/>
          </FormField>
          <FormField label="人工确认的故障层" description="证据不足时留空。">
            <Multiselect options={event.replay_layers} selectedOptions={layers} disabled={busy}
              onChange={({detail}) => setLayers(detail.selectedOptions)} placeholder="选择故障层"/>
          </FormField>
          <FormField label="人工确认的复测结果">
            <Select options={outcomes} selectedOption={outcome} placeholder="选择复测结论" disabled={busy}
              onChange={({detail}) => {setOutcome(detail.selectedOption); setFailed([]); setPending([]);}}/>
          </FormField>
          {outcome?.value === 'not_recovered' && <FormField label="超限指标">
            <Multiselect options={rules.filter(rule => !pending.some(item => item.value === rule.value))}
              selectedOptions={failed} disabled={busy} onChange={({detail}) => setFailed(detail.selectedOptions)}
              placeholder="选择超限指标"/>
          </FormField>}
          {outcome && outcome.value !== 'recovered' && <FormField label="待核实指标">
            <Multiselect options={rules.filter(rule => !failed.some(item => item.value === rule.value))}
              selectedOptions={pending} disabled={busy} onChange={({detail}) => setPending(detail.selectedOptions)}
              placeholder="选择待核实指标"/>
          </FormField>}
        </>}
      </SpaceBetween>
    </Modal>}
  </Container>;
}
