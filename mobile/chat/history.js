// 快照只包含最近一页。已加载的更早记录也要按同一次清理的保留清单更新。
export const initialHistory = {messages:[], hasMore:false, revision:0, retained:[]};

function merge(current, updates) {
  const byId = new Map(current.map(m=>[m.id,m]));
  updates.forEach(m=>byId.set(m.id,m));
  return [...byId.values()].sort((a,b)=>a.seq-b.seq);
}

function afterClear(rows, ids) {
  const retained = new Set(ids);
  return rows.map(row=>row.replay && !retained.has(row.id) && !row.media?.mime_type?.startsWith('audio/')
    ? {...row,replay:false} : row);
}

export function historyReducer(state, {type,payload:p}) {
  if (type === 'snapshot') {
    const history = p.snapshot.history;
    if (state.profile !== p.profile_version || state.runtime !== p.runtime_id) {
      return {messages:history.messages, hasMore:history.has_more, profile:p.profile_version,
        runtime:p.runtime_id, revision:p.cache_revision, retained:p.retained_ids};
    }
    if (p.cache_revision < state.revision) return state;
    const rows = p.cache_revision > state.revision ? afterClear(state.messages,p.retained_ids) : state.messages;
    return {...state, messages:merge(rows,history.messages), revision:p.cache_revision, retained:p.retained_ids};
  }
  if (type === 'cache.cleared') {
    if (p.cache_revision <= state.revision) return state;
    return {...state, messages:afterClear(state.messages,p.retained_ids),
      revision:p.cache_revision, retained:p.retained_ids};
  }
  if (type === 'older') {
    if (state.profile !== p.profile || state.runtime !== p.runtime) return state;
    const rows = p.revision < state.revision ? afterClear(p.messages,state.retained) : p.messages;
    return {...state, messages:merge(rows,state.messages), hasMore:p.has_more};
  }
  return {...state, messages:merge(state.messages,[p.message])};
}
