import assert from 'node:assert/strict';
import test from 'node:test';
import {historyReducer,initialHistory} from './history.js';

const rows = [
  {seq:1,id:'held',replay:true},
  {seq:2,id:'removed',replay:true},
  {seq:3,id:'imported',replay:true,media:{mime_type:'audio/wav',available:true}},
];
const page = {type:'older',payload:{profile:'a',runtime:'r',revision:0,messages:rows,has_more:false}};
const cleared = {type:'cache.cleared',payload:{cache_revision:1,retained_ids:['held']}};
function snapshot(revision,profile='a') {
  return {type:'snapshot',payload:{runtime_id:'r',profile_version:profile,cache_revision:revision,
    retained_ids:revision===1?['held']:[],snapshot:{history:{has_more:true,messages:[{seq:4,id:'latest'}]}}}};
}

test('清理与刷新、历史分页重叠，失败项和导入录音仍可重播',()=>{
  for (const actions of [
    [page,cleared,snapshot(1)], [page,snapshot(1),cleared], [page,snapshot(1)],
    [cleared,page], [snapshot(1),page], [snapshot(1),cleared,page],
  ]) {
    const state = [snapshot(0),...actions].reduce(historyReducer,initialHistory);
    assert.deepEqual(state.messages.filter(m=>m.replay).map(m=>m.id), ['held','imported']);
    assert.equal(state.hasMore,false);
  }
});

test('迟到的清理事件不影响新缓存，下一次清理以新的保留清单为准',()=>{
  const published = {type:'message.updated',payload:{message:{seq:4,id:'latest',replay:true}}};
  const state = [snapshot(0),page,snapshot(1),published,cleared].reduce(historyReducer,initialHistory);
  assert.equal(state.messages.at(-1).replay,true);
  const next = [snapshot(2),cleared].reduce(historyReducer,state);
  assert.deepEqual(next.messages.filter(m=>m.replay).map(m=>m.id), ['imported']);
  const changed = [snapshot(0,'b'),page].reduce(historyReducer,next);
  assert.deepEqual(changed.messages.map(m=>m.id), ['latest']);
});
