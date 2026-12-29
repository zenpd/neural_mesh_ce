import { NavLink, useLocation } from 'react-router-dom'
import { Activity, AppWindow, Bell, Boxes, CircleHelp, FileUp, LayoutDashboard, Layers, LogOut, Network, ShieldCheck, UsersRound, Waypoints } from 'lucide-react'
import type { ReactNode } from 'react'
import { useAuth } from '../../auth/AuthContext'
import { DEFAULT_MESH_SCOPE, MeshScopeProvider } from '../../context/MeshScopeContext'
import { getMeshNodes, getWaitingForMe } from '../../services/api'
import type { CompanyId } from '../../services/api'
import { useEffect, useRef, useState } from 'react'

const NAV = [
  { to: '/', label: 'Dashboard', icon: LayoutDashboard },
  { to: '/ask', label: 'Ask NeuralMesh', icon: Network },
  { to: '/experts', label: 'Expert Finder', icon: UsersRound },
  { to: '/nodes', label: 'Mesh Nodes', icon: Boxes },
  { to: '/governance', label: 'Governance', icon: ShieldCheck },
  { to: '/domains', label: 'Domains', icon: Layers },
  { to: '/data-ingest', label: 'Data ingest', icon: FileUp },
  { to: '/context-graph', label: 'Context graph', icon: Waypoints },
  { to: '/applications', label: 'Applications', icon: AppWindow },
  { to: '/admin', label: 'Admin', icon: Activity, adminOnly: true }, // the route answers 403 to anyone else
]

const SCOPES: { id: string; label: string; nodes: CompanyId[] }[] = [
  { id: 'all', label: 'All connected companies', nodes: DEFAULT_MESH_SCOPE },
  { id: 'ceat-kec', label: 'CEAT + KEC', nodes: ['ceat', 'kec'] },
  { id: 'zensar', label: 'Zensar only', nodes: ['zensar'] },
  { id: 'ceat-harrisons', label: 'CEAT + Harrisons', nodes: ['ceat', 'harrisons'] },
]

export default function AppShell({ children }: { children: ReactNode }) {
  const { user, signOut } = useAuth()
  const isAdmin = user?.roles.includes('mesh_admin') ?? false
  const [selectedNodes, choose] = useState<CompanyId[]>(DEFAULT_MESH_SCOPE)
  const chosen = useRef(false) // a scope the person picked while the companies were still loading stays
  const setSelectedNodes = (nodes: CompanyId[]) => { chosen.current = true; choose(nodes) }
  const [allNodes, setAllNodes] = useState<CompanyId[]>(DEFAULT_MESH_SCOPE)
  useEffect(() => {
    getMeshNodes().then(({ data }) => {
      const ids = data.nodes.map((node) => node.node_id)
      setAllNodes(ids)
      if (!chosen.current) choose(ids)
    }).catch(() => undefined)
  }, [])
  const scopes = SCOPES.map((scope) => (scope.id === 'all' ? { ...scope, nodes: allNodes } : scope))
  const scopeId = scopes.find((scope) => scope.nodes.length === selectedNodes.length && scope.nodes.every((node) => selectedNodes.includes(node)))?.id ?? 'custom'
  // On a phone the menu is one scrolling row: bring the page's tab into view, so the active tab is never off-screen.
  const { pathname } = useLocation()
  // the mark on Governance: something waits for a decision of this person's side. Asked with every page, and after a decision
  const [waiting, setWaiting] = useState(0)
  useEffect(() => {
    const count = () => { getWaitingForMe().then(({ data }) => setWaiting(data.waiting)).catch(() => undefined) }
    count()
    window.addEventListener('neuralmesh:decided', count)
    return () => window.removeEventListener('neuralmesh:decided', count)
  }, [pathname])
  const navRef = useRef<HTMLElement>(null)
  useEffect(() => {
    const nav = navRef.current
    const active = nav?.querySelector<HTMLElement>('.mesh-nav-link.active')
    if (!nav || !active || nav.scrollWidth <= nav.clientWidth) return
    const navBox = nav.getBoundingClientRect()
    const tabBox = active.getBoundingClientRect()
    nav.scrollLeft += tabBox.left + tabBox.width / 2 - (navBox.left + navBox.width / 2)
  }, [pathname])
  const initials = user?.display_name.split(/\s+/).map((part) => part[0]).slice(0, 2).join('').toUpperCase() ?? 'GS'

  return (
    <MeshScopeProvider value={{ selectedNodes, limited: selectedNodes.length < allNodes.length, setSelectedNodes }}>
      <div className="mesh-app min-h-screen">
        <aside className="mesh-sidebar">
          <NavLink to="/" className="mesh-brand" aria-label="RPG NeuralMesh dashboard">
            <span className="mesh-brand-mark"><Network size={18} /></span>
            <span>RPG NeuralMesh</span>
          </NavLink>
          <nav ref={navRef} className="mesh-nav" aria-label="Main navigation">
            {NAV.filter((item) => !('adminOnly' in item) || isAdmin).map(({ to, label, icon: Icon }) => (
              <NavLink key={to} to={to} end={to === '/'} className={({ isActive }) => `mesh-nav-link ${isActive ? 'active' : ''}`}>
                <Icon size={17} strokeWidth={1.8} />
                <span>{label}</span>
                {to === '/governance' && waiting > 0 && <span className="mesh-nav-mark" role="img" aria-label={`${waiting} waiting for your decision`} title={`${waiting} waiting for your decision`} />}
              </NavLink>
            ))}
          </nav>
          <div className="mesh-sidebar-foot"><span className="mesh-status-dot" />Synthetic data pilot</div>
        </aside>

        <div className="mesh-main">
          <header className="mesh-topbar">
            <label className="mesh-scope-control">
              <span>Scope</span>
              <select
                aria-label="Company scope"
                value={scopeId}
                onChange={(event) => {
                  const scope = scopes.find((item) => item.id === event.target.value)
                  if (scope) setSelectedNodes(scope.nodes)
                }}
              >
                {scopes.map((scope) => <option key={scope.id} value={scope.id}>{scope.label}</option>)}
                <option value="custom">Custom selection</option>
              </select>
            </label>
            <div className="mesh-topbar-actions">
              <NavLink to="/governance" className="mesh-icon-button" title="Approvals and governance" aria-label="Approvals and governance"><Bell size={17} /></NavLink>
              <div className="mesh-user-avatar" aria-hidden="true">{initials}</div>
              <div className="mesh-user-copy"><strong>{user?.display_name}</strong><span>{user?.roles_changed ? 'Your roles changed: sign out and in again to use them' : user?.company_name}</span></div>
              <button type="button" title="Sign out" aria-label="Sign out" onClick={signOut} className="mesh-icon-button"><LogOut size={16} /></button>
              <button type="button" title="Help" aria-label="Help" className="mesh-icon-button mesh-help" onClick={() => window.dispatchEvent(new Event('neuralmesh:help'))}><CircleHelp size={17} /></button>
            </div>
          </header>
          <main className="mesh-content">{children}</main>
        </div>
      </div>
    </MeshScopeProvider>
  )
}
