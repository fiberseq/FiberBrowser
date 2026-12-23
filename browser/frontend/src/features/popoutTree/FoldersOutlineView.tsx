import { useState, type DragEvent as ReactDragEvent } from 'react';
import { ChevronDown, FolderOpen, Pencil, Plus, Trash } from '../../components/ui/Icons';
import { NodeActionMenu, NodeStatusChip, TwinUnitBadges, type NodeUiCallbacks } from './NodeActionMenu';
import type { PopoutTreeFolder, TreeGroup, TwinUnit } from './types';

interface Props {
  groups: readonly TreeGroup[];
  folders: readonly PopoutTreeFolder[];
  callbacks: NodeUiCallbacks;
  onCreateFolder: (name: string) => void;
  onRenameFolder: (folderId: string, name: string) => void;
  onDeleteFolder: (folderId: string) => void;
}

function parseDraggedNodeIds(e: ReactDragEvent): string[] {
  const raw = e.dataTransfer.getData('application/x-fiberbrowser-popout-nodes')
    || e.dataTransfer.getData('text/plain');
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed.map(String).filter(Boolean) : [];
  } catch {
    return [];
  }
}

function OutlineRow({
  unit,
  depth,
  callbacks,
}: {
  unit: TwinUnit;
  depth: number;
  callbacks: NodeUiCallbacks;
}) {
  const [expanded, setExpanded] = useState(true);
  const isSelected = unit.nodeIds.every(id => callbacks.selectedNodeIds.has(id));
  const isClosed = unit.status === 'closed';
  const isActive = unit.status === 'active';
  const hasChildren = unit.children.length > 0;

  return (
    <div data-testid={`popout-outline-branch-${unit.primaryNodeId}`}>
      <div
        role="button"
        tabIndex={0}
        draggable={unit.kind === 'popout'}
        onDragStart={e => {
          if (unit.kind !== 'popout') return;
          e.dataTransfer.setData('application/x-fiberbrowser-popout-nodes', JSON.stringify(unit.nodeIds));
          e.dataTransfer.setData('text/plain', JSON.stringify(unit.nodeIds));
          e.dataTransfer.effectAllowed = 'move';
        }}
        onClick={e => callbacks.onActivate(unit.primaryNodeId, e.shiftKey)}
        onKeyDown={e => {
          if (e.target !== e.currentTarget) return;
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            callbacks.onActivate(unit.primaryNodeId, e.shiftKey);
          }
        }}
        style={{ paddingLeft: 6 + depth * 14 }}
        data-testid={`popout-folder-node-${unit.primaryNodeId}`}
        data-status={unit.status}
        data-cross-listed={unit.isCrossListed ? 'true' : undefined}
        className={`flex flex-nowrap cursor-pointer items-center gap-1 rounded px-1.5 py-1 text-[11.5px] transition-colors hover:bg-gray-100/80 dark:hover:bg-white/10 ${
          isActive ? 'bg-brand-50/70 font-medium dark:bg-brand-500/15' : ''
        } ${isClosed ? 'opacity-60' : ''}`}
      >
        {hasChildren ? (
          <button
            type="button"
            onClick={e => { e.stopPropagation(); setExpanded(v => !v); }}
            className="flex h-4 w-4 flex-shrink-0 items-center justify-center rounded hover:bg-gray-200/70 dark:hover:bg-white/10"
            aria-label={expanded ? 'Collapse children' : 'Expand children'}
          >
            <ChevronDown size={10} className={`transition-transform ${expanded ? '' : '-rotate-90'}`} />
          </button>
        ) : (
          <span className="w-4 flex-shrink-0" aria-hidden="true" />
        )}
        {unit.kind === 'popout' && (
          <input
            type="checkbox"
            checked={isSelected}
            onChange={() => callbacks.onToggleSelect(unit.nodeIds)}
            onClick={e => e.stopPropagation()}
            aria-label={`Select ${unit.displayTitle}`}
            className="h-3 w-3 flex-shrink-0 accent-brand-600"
          />
        )}
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5">
            <TwinUnitBadges unit={unit} />
            {unit.differentWindowFromParent && unit.windowBadge && !unit.isCrossListed && (
              <button
                type="button"
                onClick={e => { e.stopPropagation(); callbacks.onJumpWindow(unit); }}
                data-testid={`popout-window-badge-${unit.primaryNodeId}`}
                className="flex-shrink-0 rounded bg-indigo-500/15 px-1 text-[9.5px] font-medium text-indigo-700 dark:text-indigo-300"
              >
                {unit.windowBadge}
              </button>
            )}
            {unit.isCrossListed && unit.crossListOrigin && (
              <span className="flex-shrink-0 rounded bg-purple-500/10 px-1 text-[9.5px] text-purple-700 dark:text-purple-300">
                ↪ {unit.crossListOrigin}
              </span>
            )}
          </div>
          {unit.note && (
            <div className="truncate text-[10px] italic text-gray-500 dark:text-gray-400">{unit.note}</div>
          )}
        </div>
        <span className="flex-shrink-0 text-[10px] tabular-nums text-gray-400">
          {unit.kind === 'popout' ? unit.totalReads.toLocaleString() : ''}
        </span>
        <NodeStatusChip status={unit.status} />
        <NodeActionMenu unit={unit} callbacks={callbacks} />
      </div>

      {hasChildren && expanded && (
        <div>
          {unit.children.map(ch => (
            <OutlineRow key={`${unit.unitId}>${ch.unitId}`} unit={ch} depth={depth + 1} callbacks={callbacks} />
          ))}
        </div>
      )}
    </div>
  );
}

function FolderDropSection({
  group,
  callbacks,
  onRenameFolder,
  onDeleteFolder,
}: {
  group: TreeGroup;
  callbacks: NodeUiCallbacks;
  onRenameFolder: (folderId: string, name: string) => void;
  onDeleteFolder: (folderId: string) => void;
}) {
  const [open, setOpen] = useState(true);
  const [dragOver, setDragOver] = useState(false);
  const [editing, setEditing] = useState(false);
  const [draftName, setDraftName] = useState(group.label);
  const isDropTarget = group.kind === 'folder' || group.kind === 'unfiled';
  const dropKey = group.kind === 'folder' ? group.folderId! : 'unfiled';

  const handleDrop = (e: ReactDragEvent) => {
    if (!isDropTarget) return;
    e.preventDefault();
    e.stopPropagation();
    setDragOver(false);
    const ids = parseDraggedNodeIds(e);
    if (ids.length > 0) {
      callbacks.onMoveToFolder(ids, group.kind === 'folder' ? group.folderId ?? null : null);
    }
  };

  return (
    <div
      onDragOver={isDropTarget ? e => { e.preventDefault(); e.stopPropagation(); e.dataTransfer.dropEffect = 'move'; setDragOver(true); } : undefined}
      onDragLeave={isDropTarget ? e => { e.stopPropagation(); setDragOver(false); } : undefined}
      onDrop={isDropTarget ? handleDrop : undefined}
      data-testid={isDropTarget ? `popout-folder-drop-${dropKey}` : `popout-outline-group-${group.id}`}
      className={`rounded-md border transition-colors ${
        dragOver
          ? 'border-brand-500 bg-brand-50/70 ring-1 ring-brand-500 dark:bg-brand-500/20'
          : 'border-gray-200/80 bg-white/50 dark:border-white/10 dark:bg-white/[0.02]'
      }`}
    >
      {group.kind !== 'all' && (
        <div className="flex flex-nowrap items-center gap-1 px-2 py-1 text-[11px] font-semibold text-gray-700 dark:text-gray-200">
          <button type="button" onClick={() => setOpen(v => !v)} className="flex flex-nowrap min-w-0 flex-1 items-center gap-1 text-left">
            <ChevronDown size={10} className={`flex-shrink-0 text-gray-400 transition-transform ${open ? '' : '-rotate-90'}`} />
            {isDropTarget && <FolderOpen size={12} className="flex-shrink-0 text-amber-500" />}
            {editing ? (
              <input
                type="text"
                value={draftName}
                autoFocus
                onClick={e => e.stopPropagation()}
                onChange={e => setDraftName(e.target.value)}
                onKeyDown={e => {
                  e.stopPropagation();
                  if (e.key === 'Enter' && draftName.trim()) {
                    onRenameFolder(group.folderId!, draftName.trim());
                    setEditing(false);
                  } else if (e.key === 'Escape') {
                    setDraftName(group.label);
                    setEditing(false);
                  }
                }}
                onBlur={() => {
                  if (draftName.trim() && draftName.trim() !== group.label) {
                    onRenameFolder(group.folderId!, draftName.trim());
                  }
                  setEditing(false);
                }}
                className="min-w-0 flex-1 rounded border border-brand-400 bg-white px-1 py-0 text-[11px] dark:bg-dark-bg"
              />
            ) : (
              <span className="truncate">{group.label}</span>
            )}
            <span className="text-[10px] font-normal text-gray-400">
              ({group.roots.length + group.crossListed.length})
            </span>
          </button>
          {group.kind === 'folder' && group.folderId && !editing && (
            <>
              <button
                type="button"
                onClick={() => { setDraftName(group.label); setEditing(true); }}
                className="rounded p-0.5 text-gray-400 hover:bg-gray-200/70 hover:text-gray-700 dark:hover:bg-white/10"
                title="Rename folder"
                data-testid={`popout-folder-rename-${group.folderId}`}
              >
                <Pencil size={10} />
              </button>
              <button
                type="button"
                onClick={() => onDeleteFolder(group.folderId!)}
                className="rounded p-0.5 text-gray-400 hover:bg-red-100 hover:text-red-600 dark:hover:bg-red-500/20"
                title="Delete folder (nodes stay unfiled)"
                data-testid={`popout-folder-delete-${group.folderId}`}
              >
                <Trash size={10} />
              </button>
            </>
          )}
        </div>
      )}

      {open && (
        <div className="px-1 pb-1">
          {group.roots.length === 0 && group.crossListed.length === 0 && isDropTarget && (
            <div className="px-2 py-1 text-[10.5px] italic text-gray-400">
              Drag pop-outs here
            </div>
          )}
          {group.roots.map(u => (
            <OutlineRow key={u.unitId} unit={u} depth={0} callbacks={callbacks} />
          ))}
          {group.crossListed.map(u => (
            <OutlineRow key={`xl:${group.id}:${u.unitId}`} unit={u} depth={0} callbacks={callbacks} />
          ))}
          {group.subgroups?.map(sg => (
            <div key={sg.id} className="ml-3 mt-1">
              <FolderDropSection
                group={sg}
                callbacks={callbacks}
                onRenameFolder={onRenameFolder}
                onDeleteFolder={onDeleteFolder}
              />
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export function FoldersOutlineView({
  groups,
  folders,
  callbacks,
  onCreateFolder,
  onRenameFolder,
  onDeleteFolder,
}: Props) {
  const [creating, setCreating] = useState(false);
  const [newName, setNewName] = useState('');
  const [dragFolderId, setDragFolderId] = useState<string | null>(null);
  const showingFolderGroups = groups.some(g => g.kind === 'folder' || g.kind === 'unfiled');

  const submitCreate = () => {
    const trimmed = newName.trim();
    if (!trimmed) return;
    onCreateFolder(trimmed);
    setNewName('');
    setCreating(false);
  };

  return (
    <div className="space-y-1.5" data-testid="popout-tree-canvas-folders">
      <div className="flex items-center gap-1">
        {creating ? (
          <div className="flex flex-1 items-center gap-1">
            <input
              type="text"
              value={newName}
              autoFocus
              placeholder="Folder name…"
              data-testid="popout-new-folder-input"
              onChange={e => setNewName(e.target.value)}
              onKeyDown={e => {
                if (e.key === 'Enter') submitCreate();
                else if (e.key === 'Escape') { setCreating(false); setNewName(''); }
              }}
              className="min-w-0 flex-1 rounded border border-gray-300 px-1.5 py-0.5 text-[11.5px] dark:border-gray-600 dark:bg-dark-bg dark:text-gray-200"
            />
            <button
              type="button"
              onClick={submitCreate}
              data-testid="popout-new-folder-submit"
              className="rounded bg-brand-600 px-2 py-0.5 text-[11px] font-medium text-white hover:bg-brand-700"
            >
              Add
            </button>
          </div>
        ) : (
          <button
            type="button"
            onClick={() => setCreating(true)}
            data-testid="popout-tree-new-folder"
            className="inline-flex items-center gap-1 rounded border border-gray-200 bg-white px-2 py-0.5 text-[11px] text-gray-700 hover:bg-gray-50 dark:border-white/10 dark:bg-white/5 dark:text-gray-200"
          >
            <Plus size={11} /> New folder
          </button>
        )}
      </div>

      {/* When grouped by window/dataset/none inside Folders view, keep user folders right on top as drop targets */}
      {!showingFolderGroups && folders.length > 0 && (
        <div className="flex flex-wrap gap-1" data-testid="popout-folder-drop-tray">
          {folders.map(f => (
            <div
              key={f.id}
              data-testid={`popout-folder-drop-${f.id}`}
              onDragOver={e => { e.preventDefault(); setDragFolderId(f.id); }}
              onDragLeave={() => setDragFolderId(null)}
              onDrop={e => {
                e.preventDefault();
                setDragFolderId(null);
                const ids = parseDraggedNodeIds(e);
                if (ids.length > 0) callbacks.onMoveToFolder(ids, f.id);
              }}
              className={`inline-flex items-center gap-1 rounded border px-2 py-0.5 text-[10.5px] ${
                dragFolderId === f.id
                  ? 'border-brand-500 bg-brand-50 text-brand-700 dark:bg-brand-500/20 dark:text-brand-200'
                  : 'border-dashed border-gray-300 text-gray-600 dark:border-gray-600 dark:text-gray-300'
              }`}
              title={`Drop pop-outs into "${f.name}"`}
            >
              <FolderOpen size={11} className="text-amber-500" />
              <span>{f.name}</span>
            </div>
          ))}
        </div>
      )}

      {groups.map(g => (
        <FolderDropSection
          key={g.id}
          group={g}
          callbacks={callbacks}
          onRenameFolder={onRenameFolder}
          onDeleteFolder={onDeleteFolder}
        />
      ))}
    </div>
  );
}
