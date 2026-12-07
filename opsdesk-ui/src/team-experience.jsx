import React, {useState} from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Container from '@cloudscape-design/components/container';
import FormField from '@cloudscape-design/components/form-field';
import Header from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import Modal from '@cloudscape-design/components/modal';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Textarea from '@cloudscape-design/components/textarea';

const when = value => new Date(value * 1000).toLocaleString('zh-CN', {hour12: false});
const status = {active: ['success', '可复用'], withdrawn: ['stopped', '已撤回'], outdated: ['warning', '服务配置已变更']};

function ExperienceText({item}) {
  return <SpaceBetween size="xs">
    <Box fontWeight="bold">{item.summary}</Box>
    <Box>适用条件 · {item.conditions}</Box>
    <Box>实际处置 · {item.note}</Box>
    <Box color="text-body-secondary">{when(item.confirmed_at)} · {item.confirmed_by} 确认</Box>
  </SpaceBetween>;
}

export function ExperienceMatches({entries = [], onSource}) {
  if (!entries.length) return null;
  return <Container header={<Header variant="h2" description="可用来选择下一步查询。当前结论以本次现场证据为准。">
    相似已确认事件
  </Header>}>
    <SpaceBetween size="m">{entries.map(item => <div key={item.id}>
      <ExperienceText item={item}/>
      <SpaceBetween direction="horizontal" size="s">
        <Button variant="inline-link" onClick={() => onSource(item.event_id)}>查看原事件</Button>
        {!item.active && <StatusIndicator type="stopped">仅供历史追溯</StatusIndicator>}
      </SpaceBetween>
    </div>)}</SpaceBetween>
  </Container>;
}

export function ExperienceReview({event, teamRequest, onSave}) {
  const records = event.experience_history || [];
  const [form, setForm] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const canConfirm = event.can_confirm_experience && !records.some(item => item.status !== 'withdrawn');
  function open(values) {
    setError('');
    setForm(values);
  }
  async function submit() {
    setError('');
    setBusy(true);
    try {
      const result = await teamRequest('/api/team/events/' + event.id + '/experience', {body: form});
      onSave(event.id, result.experience_history);
      setForm(null);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
    }
  }
  const assign = field => ({detail}) => setForm(current => ({...current, [field]: detail.value}));
  const confirming = form?.operation === 'confirm';
  const limits = {summary: 180, conditions: 350, note: 500, reason: 300};
  const issue = field => form[field].length > limits[field] ? '最多 ' + limits[field] + ' 字' : undefined;
  const valid = form && (confirming ?
    ['summary', 'conditions', 'note'].every(field => form[field].trim() && !issue(field)) :
      Boolean(form.reason.trim() && !issue('reason')));
  return <Container header={<Header variant="h2" actions={canConfirm && <Button
    onClick={() => open({operation: 'confirm', summary: '', conditions: '', note: ''})}>确认经验</Button>}>
    事件经验
  </Header>}>
    {records.length > 0 ? <SpaceBetween size="l">{records.map(item => {
      const [type, label] = status[item.status];
      return <SpaceBetween key={item.id} size="xs">
        <SpaceBetween direction="horizontal" size="s">
          <StatusIndicator type={type}>{label}</StatusIndicator>
          {event.can_edit_experience && item.status !== 'withdrawn' && <Button variant="inline-link"
            onClick={() => open({operation: 'withdraw', experience_id: item.id, reason: ''})}>撤回</Button>}
        </SpaceBetween>
        <ExperienceText item={item}/>
        {item.withdrawn_at != null && <Box color="text-body-secondary">
          {when(item.withdrawn_at)} · {item.withdrawn_by} 撤回 · {item.withdrawal_reason}
        </Box>}
      </SpaceBetween>;
    })}</SpaceBetween> : <Box color="text-body-secondary">
      {canConfirm ? '确认后，同一服务的后续调查可引用这次经过复测的经验。' : event.can_edit_experience ?
        '暂无经验，确认需要当前服务配置下的达标复测。' : '暂无经验。该服务的知识库维护人员可确认。'}
    </Box>}
    {form && <Modal visible header={confirming ? '确认处置经验' : '撤回处置经验'} onDismiss={() => {if (!busy) setForm(null);}}
      footer={<Box float="right"><SpaceBetween direction="horizontal" size="s">
        <Button disabled={busy} onClick={() => setForm(null)}>取消</Button>
        <Button variant="primary" loading={busy} disabled={!valid} onClick={submit}>{confirming ? '确认并启用' : '确认撤回'}</Button>
      </SpaceBetween></Box>}>
      <SpaceBetween size="m">
        {error && <Alert type="error">{error}</Alert>}
        {confirming ? <>
          <FormField label="故障现象" description="填写便于检索的信号，例如订单接口 502 和上游等待。" errorText={issue('summary')}>
            <Input value={form.summary} onChange={assign('summary')} />
          </FormField>
          <FormField label="适用条件" description="填写这次确实观察到的特征和可复用的范围。" errorText={issue('conditions')}>
            <Textarea value={form.conditions} onChange={assign('conditions')} />
          </FormField>
          <FormField label="已实施的处置" description="记录实际操作，不把未实施的建议写作既定经验。" errorText={issue('note')}>
            <Textarea value={form.note} onChange={assign('note')} />
          </FormField>
        </> : <FormField label="撤回原因" errorText={issue('reason')}>
          <Textarea value={form.reason} onChange={assign('reason')} />
        </FormField>}
      </SpaceBetween>
    </Modal>}
  </Container>;
}
