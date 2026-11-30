import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { useLocation } from "react-router-dom";
import { ChevronDown, ChevronRight, Folder, FolderOpen, List, MapPin, Search, UserRound } from "lucide-react";
import type { MonitoredAccount } from "../../types/focusUsers";
import { AccountAvatar } from "./AccountAvatar";
import type { FocusFolder } from "../../services/focusUsers";
import "../../styles/focus-folders.css";

function readExpanded(storageKey: string, folders: FocusFolder[], destination?: FocusFolder): string[] {
  let expanded = folders.length ? [folders[0].id] : [];
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(storageKey) ?? "null");
    if (Array.isArray(saved)) expanded = saved.filter((id) => folders.some((group) => group.id === id));
  } catch { /* Use the default when browser storage is unavailable. */ }
  return destination ? [...new Set([...expanded, destination.id])] : expanded;
}

function FolderHeading({ folder, count, opened, onToggle }: {
  folder: FocusFolder; count: number; opened: boolean; onToggle: () => void;
}) {
  const title = useRef<HTMLElement>(null);
  const [clipped, setClipped] = useState(false);
  useLayoutEffect(() => {
    const label = title.current;
    if (!label || !opened) return;
    const measure = () => setClipped(label.scrollWidth > label.clientWidth);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(label);
    return () => observer.disconnect();
  }, [opened, folder.title]);

  const Icon = opened ? FolderOpen : Folder;
  return <>
    <button type="button" className="focus-folder-heading" onClick={onToggle} title={folder.title}
      aria-expanded={opened} aria-controls={opened ? `focus-folder-${folder.id}` : undefined}>
      {opened ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
      <Icon size={17} className="focus-folder-icon" />
      <span className="focus-folder-label">
        <strong ref={title}>{folder.title}</strong>
        {folder.region && <small><MapPin size={11} />调查地域 · {folder.region}</small>}
      </span>
      <span className="focus-folder-count">{count}</span>
    </button>
    {opened && clipped && <details className="focus-folder-full-title">
      <summary>查看完整主题名</summary>
      <p>{folder.title}</p>
    </details>}
  </>;
}

export interface SidebarProps {
  folders: FocusFolder[];
  scope: string;
  loadError: string;
  onRetry: () => void;
  footer?: ReactNode;
  accounts: MonitoredAccount[];
  selectedAccountId: string;
  onSelectAccount: (accountId: string) => void;
}

export function AccountSidebar(props: SidebarProps) {
  const location = useLocation();
  return <FolderList key={props.scope + ":" + location.key} {...props} folderId={location.state?.focusFolderId}
    accountId={location.state?.focusAccountId} />;
}

function FolderList({ accounts, selectedAccountId, onSelectAccount, folders: focusFolders, scope, loadError, onRetry, footer, folderId, accountId }: SidebarProps & {
  folderId?: string; accountId?: string;
}) {
  const storageKey = "focus-folder-sidebar:v1:" + scope;
  const destination = focusFolders.find((group) => (!folderId || group.id === folderId) && accountId && group.members.includes(accountId));
  const targetRow = useRef<HTMLButtonElement>(null);
  const scrolled = useRef(false);
  const [search, setSearch] = useState("");
  const [all, setAll] = useState(false);
  const showAll = all || !!loadError || !focusFolders.length;
  const [expanded, setExpanded] = useState(() => readExpanded(storageKey, focusFolders, destination));
  const [collapsedSearch, setCollapsedSearch] = useState<string[]>([]);
  const [activeFolder, setActiveFolder] = useState(destination?.id ?? focusFolders.find((group) => group.members.includes(selectedAccountId))?.id);
  useLayoutEffect(() => {
    if (targetRow.current && !scrolled.current) {
      targetRow.current.scrollIntoView({ block: "nearest", inline: "nearest" });
      scrolled.current = true;
    }
  }, [accounts]);

  const query = search.trim().toLowerCase();
  const byId = new Map(accounts.map((account) => [account.id, account]));
  const unique = [...byId.values()];
  const matchesAccount = (account: MonitoredAccount) => [account.name, account.publicDouyinId, account.id]
    .some((value) => value.toLowerCase().includes(query));

  const groups = focusFolders.map((folder) => {
    const matchesFolder = [folder.title, folder.region, folder.id === "unknown" ? "未归组" : ""]
      .some((value) => value.toLowerCase().includes(query));
    const members = folder.members.flatMap((id) => {
      const account = byId.get(id);
      return account && (matchesFolder || matchesAccount(account)) ? [account] : [];
    });
    return { folder, members };
  }).filter((folder) => folder.members.length);
  const matchingIds = new Set(groups.flatMap((group) => group.members.map((account) => account.id)));
  const flatMatches = unique.filter((account) => matchesAccount(account) || matchingIds.has(account.id));

  useEffect(() => {
    try { localStorage.setItem(storageKey, JSON.stringify(expanded)); } catch { /* Keep state in this tab. */ }
  }, [expanded, storageKey]);

  function toggleFolder(id: string) {
    const update = query ? setCollapsedSearch : setExpanded;
    update((ids) => ids.includes(id) ? ids.filter((old) => old !== id) : [...ids, id]);
  }

  function accountRow(account: MonitoredAccount, folderId?: string) {
    const selected = account.id === selectedAccountId && (!folderId || activeFolder === folderId);
    return (
      <button type="button" key={account.id} className={`account-list-item${selected ? " is-selected" : ""}`}
        ref={destination && folderId === destination.id && account.id === accountId ? targetRow : undefined}
        aria-current={selected ? "true" : undefined}
        onClick={() => {
          const selectedFolder = folderId ?? groups.find((group) => group.members.some((member) => member.id === account.id))?.folder.id;
          if (selectedFolder) setActiveFolder(selectedFolder);
          onSelectAccount(account.id);
        }}>
        <AccountAvatar name={account.name} src={account.avatarUrl} variant="list" />
        <span className="account-list-content">
          <span className="account-list-name">{account.name}</span>
          {account.publicDouyinId && account.platform === "抖音" && (
            <span className="account-list-scope">抖音号：{account.publicDouyinId}</span>
          )}
        </span>
      </button>
    );
  }

  return (
    <aside className="account-sidebar focus-folder-sidebar">
      <div className="sidebar-title"><UserRound size={18} /><span>重点用户</span></div>
      <label className="sidebar-search">
        <Search size={16} />
        <input type="search" aria-label="搜索账号、主题或地域" placeholder="搜索账号、主题或地域" value={search}
          onChange={(event) => { setSearch(event.target.value); setCollapsedSearch([]); }} />
      </label>
      <div className="focus-folder-views" aria-label="浏览方式">
        <button type="button" aria-pressed={!showAll} disabled={!!loadError || !focusFolders.length} onClick={() => setAll(false)}><Folder size={14} />调查主题</button>
        <button type="button" aria-pressed={showAll} onClick={() => setAll(true)}><List size={14} />全部账号 <span>{unique.length}</span></button>
      </div>
      {loadError && <div className="sidebar-empty" role="alert">{loadError} <button type="button" className="text-link" onClick={onRetry}>重试</button></div>}
      <div className="account-list focus-folder-tree">
        {showAll ? flatMatches.map((account) => accountRow(account)) :
          groups.map(({ folder, members }) => {
            const opened = query ? !collapsedSearch.includes(folder.id) : expanded.includes(folder.id);
            return <div className="focus-folder-group" key={folder.id}>
              <FolderHeading folder={folder} count={members.length} opened={opened} onToggle={() => toggleFolder(folder.id)} />
              {opened && <div id={`focus-folder-${folder.id}`} className="focus-folder-members">
                {members.map((account) => accountRow(account, folder.id))}
              </div>}
            </div>;
          })}
        {(showAll ? !flatMatches.length : !groups.length) && <div className="sidebar-empty">没有匹配的账号或主题</div>}
      </div>
      {footer}
    </aside>
  );
}
