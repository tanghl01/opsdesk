import React, {useCallback, useEffect, useState} from 'react';
import {createRoot} from 'react-dom/client';
import Alert from '@cloudscape-design/components/alert';
import AppLayout from '@cloudscape-design/components/app-layout';
import Box from '@cloudscape-design/components/box';
import BreadcrumbGroup from '@cloudscape-design/components/breadcrumb-group';
import Button from '@cloudscape-design/components/button';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import Link from '@cloudscape-design/components/link';
import Modal from '@cloudscape-design/components/modal';
import SideNavigation from '@cloudscape-design/components/side-navigation';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Table from '@cloudscape-design/components/table';
import TopNavigation from '@cloudscape-design/components/top-navigation';
import {applyTheme} from '@cloudscape-design/components/theming';
import '@cloudscape-design/global-styles/index.css';
import '@fontsource-variable/noto-sans-sc';
import './styles.css';
import Connection from './connection';
import {LocalEvents, Timeline} from './events';
import TeamDesk from './team-desk';
import TeamConnections from './team-connections';
import TeamOperations from './team-operations';
import {TrialActivity} from './team-trial';
import Services from './services';
import Settings, {settingsLabels} from './settings';
import {api, isTemporaryConnectionError} from './http';

applyTheme({theme: {tokens: {
  fontFamilyBase: '"Noto Sans SC Variable", "Microsoft YaHei UI", sans-serif',
  borderRadiusContainer: '12px',
}}});

const navItems = [
  {type: 'link', text: '事件工作台', href: '#events'},
  {type: 'link', text: '智能体', href: '#agent'},
  {type: 'link', text: '服务目录', href: '#services'},
  {type: 'link', text: '实时监控', href: '#monitor'},
];
const configItems = [{type: 'divider'}, {type: 'section', text: '设置', items: [
  {type: 'link', text: '监控接入', href: '#connections'},
  ...Object.entries(settingsLabels).map(([key, text]) => ({type: 'link', text, href: '#' + key})),
]}];
const names = {events: '事件工作台', agent: '智能体', services: '服务目录', monitor: '实时监控', connections: '监控接入', ...settingsLabels};
const eventRoute = /^#events\/([a-f0-9]{32})$/;
function current(landing = 'connections') {
  const [hash, query] = location.hash.slice(1).split('?', 2);
  const match = ('#' + hash).match(eventRoute);
  return {view: match ? 'events' : Object.hasOwn(names, hash) ? hash : landing, eventId: match?.[1] || '',
    intakeService: hash === 'connections' ? new URLSearchParams(query).get('service') || '' : ''};
}

function Monitor({dashboard, teamRequest, team, authenticated, refreshSeconds}) {
  const [flows, setFlows] = useState([]);
  const [selected, setSelected] = useState('');
  const [details, setDetails] = useState([]);
  const [error, setError] = useState('');
  const request = team ? teamRequest : api;
  useEffect(() => {
    let active = true;
    let loading = false;
    setError('');
    setDetails([]);
    if (team && !authenticated) {
      setFlows([]);
      return undefined;
    }
    async function refresh() {
      if (loading) return;
      loading = true;
      try {
        const list = await request('/api/monitor/flows');
        if (active) setFlows(list);
        if (selected) {
          const result = await request(`/api/monitor/flows/${selected}`);
          if (active) setDetails(result.events);
        }
      } catch (e) {
        if (active) setError(e.message);
      } finally {
        loading = false;
      }
    }
    refresh();
    const interval = setInterval(refresh, (refreshSeconds || 2) * 1000);
    return () => {active = false; clearInterval(interval);};
  }, [request, team, authenticated, selected, refreshSeconds]);

  return <SpaceBetween size="l">
    <Header variant="h1" description="同步网页和终端发起的实时调查。"
      actions={<Button href={dashboard} target="_blank" iconName="external">打开 Grafana</Button>}>实时监控</Header>
    {team && !authenticated && <Alert type="info">登录后可查询授权的监控和调查记录。</Alert>}
    {team && authenticated && <TeamOperations teamRequest={teamRequest} />}
    {team && authenticated && <TrialActivity teamRequest={teamRequest} />}
    {error && <Alert type="error">{error}</Alert>}
    <Table header={<Header variant="h2">调查与复测</Header>} items={flows}
      columnDefinitions={[
        {id: 'job', header: '目标', cell: flow => <Link onFollow={() => setSelected(flow.id)}>{flow.target_job}</Link>},
        {id: 'kind', header: '类型', cell: flow => flow.kind},
        {id: 'state', header: '状态', cell: flow => flow.state},
        {id: 'phase', header: '阶段', cell: flow => flow.phase},
        {id: 'tools', header: '取证次数', cell: flow => flow.tools},
      ]} empty={<Box padding="l" textAlign="center">暂无实时调查记录。</Box>} />
    {selected && <Container header={<Header variant="h2">调查轨迹</Header>}><Timeline events={details} /></Container>}
  </SpaceBetween>;
}

function updateSession(current, session) {
  if (!session) return current.session ? {...current, session: null} : current;
  const grants = new Set(session.grants);
  const changed = !current.session || current.session.access_key !== session.access_key ||
    current.session.grants.some(grant => !grants.has(grant));
  return {session, generation: current.generation + Number(changed)};
}

function App() {
  const [{view, eventId, intakeService}, setRoute] = useState(current);
  const [context, setContext] = useState(null);
  const [error, setError] = useState('');
  const [token, setToken] = useState('');
  const [{session, generation}, setAccess] = useState({session: null, generation: 0});
  const [sessionAttempt, setSessionAttempt] = useState(0);
  const [sessionWarning, setSessionWarning] = useState('');
  const [draft, setDraft] = useState('');
  const [accessOpen, setAccessOpen] = useState(false);
  const [selection, setSelection] = useState(null);
  const [navigationOpen, setNavigationOpen] = useState(() => matchMedia('(min-width: 1024px)').matches);
  const go = (value, id) => {
    location.hash = value === 'events' && id ? 'events/' + id : value;
    setRoute(current());
  };
  const openEvent = id => go('events', id);
  const openIntake = id => go(id ? 'connections?service=' + encodeURIComponent(id) : 'connections');
  const team = context?.mode === 'team';
  const authenticated = session !== null;
  const workspaceKey = team ? (authenticated ? 'team:' + generation : 'signed-out') : 'local';
  const preferred = selection?.workspaceKey === workspaceKey ? selection : null;
  const sessionExpiry = session?.expires_at;
  const accessKey = session?.access_key;
  const teamRequest = useCallback(async (path, options = {}) => {
    try {
      return await api(path, {...options, token, accessKey});
    } catch (error) {
      if (error.sessionChanged && !options.keepalive && !options.signal?.aborted) {
        setAccess(current => current.session?.access_key === accessKey ? updateSession(current, null) : current);
        setSessionAttempt(value => value + 1);
      }
      throw error;
    }
  }, [token, accessKey]);

  useEffect(() => {
    api('/api/opsdesk/context').then(data => {
      setContext(data);
      setRoute(current(data.mode === 'team' ? 'events' : data.settings?.workspace?.landing));
    }).catch(e => setError(e.message));
  }, []);
  useEffect(() => {
    if (!team) return undefined;
    let pending;
    let disposed = false;
    async function check() {
      if (pending || disposed) return;
      const controller = new AbortController();
      pending = controller;
      const deadline = setTimeout(() => controller.abort(), 10_000);
      try {
        const result = await api('/api/team/session', {token, signal: controller.signal});
        if (disposed) return;
        const valid = result.authenticated && result.expires_at * 1000 > Date.now() &&
          typeof result.access_key === 'string' && Array.isArray(result.grants);
        setAccess(current => updateSession(current, valid ? result : null));
        setSessionWarning('');
      } catch (failure) {
        if (disposed) return;
        if (controller.signal.aborted || isTemporaryConnectionError(failure)) {
          setSessionWarning('暂时无法校验登录状态，正在重试。');
          setAccess(current => current.session?.expires_at * 1000 > Date.now() ? current : updateSession(current, null));
        } else {
          setAccess(current => updateSession(current, null));
          setSessionWarning('');
        }
      } finally {
        clearTimeout(deadline);
        pending = undefined;
      }
    }
    const onVisible = () => {if (document.visibilityState === 'visible') check();};
    check();
    const timer = setInterval(check, 20_000);
    document.addEventListener('visibilitychange', onVisible);
    window.addEventListener('focus', onVisible);
    window.addEventListener('pageshow', onVisible);
    return () => {
      disposed = true;
      pending?.abort();
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
      window.removeEventListener('focus', onVisible);
      window.removeEventListener('pageshow', onVisible);
    };
  }, [team, token, sessionAttempt]);
  useEffect(() => {
    if (!sessionExpiry) return undefined;
    let timer;
    function expire() {
      const remaining = Math.ceil(sessionExpiry * 1000 - Date.now());
      if (remaining > 0) {
        timer = setTimeout(expire, Math.min(remaining, 2_147_483_647));
      } else {
        setAccess(current => current.session?.expires_at === sessionExpiry ? updateSession(current, null) : current);
      }
    }
    expire();
    return () => clearTimeout(timer);
  }, [sessionExpiry]);
  const landing = context?.mode === 'team' ? 'events' : context?.settings?.workspace?.landing;
  useEffect(() => {
    const handle = () => setRoute(current(landing));
    window.addEventListener('hashchange', handle);
    return () => window.removeEventListener('hashchange', handle);
  }, [landing]);
  const isSettings = view === 'connections' || Object.hasOwn(settingsLabels, view);
  const accountMenu = !team ? [] : context.login_path ? [
    ...(!authenticated ? [{type: 'button', text: '公司单点登录', href: context.login_path}] : []),
    ...(authenticated && context.logout_path ? [{type: 'button', text: '退出工作台', href: context.logout_path}] : []),
  ] : [{
    type: 'button', text: token ? '切换访问令牌' : authenticated ? '访问令牌' : '连接公司账号',
    onClick: () => {setDraft(''); setAccessOpen(true);},
  }];

  const content = error ? <Alert type="error">{error}</Alert> : !context ?
    <StatusIndicator type="loading">正在连接工作区</StatusIndicator> :
    (view === 'knowledge' || !team && Object.hasOwn(settingsLabels, view)) ? <Settings key={view} kind={view}
      team={team} teamRequest={teamRequest} authenticated={authenticated} defaultDashboard={context.default_dashboard}
      onSaved={team ? undefined : settings => setContext(old => ({...old,
        settings: {workspace: settings.workspace, strategies: settings.strategies, models: settings.models, templates: settings.templates},
        dashboard: settings.workspace.dashboard || old.default_dashboard}))} /> :
    view === 'connections' ? (team ? <TeamConnections teamRequest={teamRequest} authenticated={authenticated}
      dashboard={context.dashboard} onEvents={openEvent} selectedService={intakeService} onService={openIntake} /> :
      <Connection context={context} onCancel={() => go('events')}
      onDone={openEvent} onServices={() => go('services')} />) :
    view === 'services' ? <Services context={context} teamRequest={teamRequest} authenticated={authenticated} onConnection={() => go('connections')}
      onInvestigate={service => {
        setSelection({workspaceKey, binding: service.primary_binding, service: service.id});
        go('agent');
      }} /> :
    view === 'monitor' ? <Monitor dashboard={context.dashboard} teamRequest={teamRequest} team={team} authenticated={authenticated}
      refreshSeconds={context.settings?.workspace?.refresh_seconds} /> :
    team ? <TeamDesk key={view} teamRequest={teamRequest}
      authenticated={authenticated} dashboard={context.dashboard}
      agent={view === 'agent'} preferredService={preferred?.service || ''} onAgent={() => go('agent')} onEvents={openEvent} selected={eventId} /> :
    <LocalEvents key={view} context={context} agent={view === 'agent'} preferredBinding={preferred?.binding || ''} preferredService={preferred?.service || ''}
      selected={eventId} onEvent={openEvent}
      onConnection={() => go('connections')} onAgent={() => go('agent')} />;

  return <>
    <header id="opsdesk-header">
      <TopNavigation identity={{href: '#events', title: 'OpsDesk'}} utilities={accountMenu} />
    </header>
    <AppLayout
      headerSelector="#opsdesk-header"
      breadcrumbs={<BreadcrumbGroup ariaLabel="当前位置" items={[
        {text: isSettings ? '设置' : '工作台', href: isSettings ? '#workspace' : '#events'},
        {text: names[view], href: `#${view}`},
      ]} />}
      navigation={<SideNavigation activeHref={`#${view}`} header={{href: '#events', text: '工作区'}}
        items={team ? [...navItems, {type: 'link', text: '团队知识库', href: '#knowledge'},
          {type: 'link', text: '监控接入', href: '#connections'}] : [...navItems, ...configItems]}
        onFollow={event => {event.preventDefault(); go(event.detail.href.slice(1));}} />}
      navigationOpen={navigationOpen} onNavigationChange={({detail}) => setNavigationOpen(detail.open)}
      contentType={view === 'connections' && !team ? 'wizard' : 'default'} toolsHide
      ariaLabels={{navigation: '工作区导航', navigationToggle: '打开导航', navigationClose: '关闭导航'}}
      content={<div className="desk-content">
        {sessionWarning && <Alert type="warning">{sessionWarning}</Alert>}
        <React.Fragment key={workspaceKey}>{content}</React.Fragment>
      </div>}
    />
    {accessOpen && <Modal visible header="公司访问令牌" onDismiss={() => setAccessOpen(false)}
      footer={<Box float="right"><Button variant="primary" disabled={!draft.trim()} onClick={() => {
        setAccess(current => updateSession(current, null));
        setToken(draft.trim());
        setSessionAttempt(value => value + 1);
        setDraft('');
        setAccessOpen(false);
      }}>连接</Button></Box>}>
      <Input value={draft} type="password" onChange={({detail}) => setDraft(detail.value)} ariaLabel="访问令牌" />
    </Modal>}
  </>;
}

createRoot(document.getElementById('root')).render(<App />);
