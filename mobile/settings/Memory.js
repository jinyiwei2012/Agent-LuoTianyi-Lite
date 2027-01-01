import React, {useCallback, useEffect, useState} from 'react';
import {View} from 'react-native';
import {invoke} from '../runtime';
import {Button, Caption, Section, Toggle, useSettings} from './controls';

const PAGE = 25;
const RETRIEVE = '长期回忆会把查询和候选记忆发送给向量模型与重排模型，可能产生费用。关闭后不自动检索。已保存的本地记忆会保留。';
const BUILD = '将分批上传个人记忆到已配置的向量服务，建立本机检索索引，可能产生费用。取消不会撤回已发出的请求。索引完成后可以在聊天时回忆旧事。';

export default function Memory() {
  const {snapshot, run, dialog, notify} = useSettings();
  const [list,setList] = useState([]);
  const [offset,setOffset] = useState(0);
  const [status,setStatus] = useState(snapshot.memory.recall);
  const [revision,setRevision] = useState(0);
  const reload = useCallback(()=>setRevision(n=>n+1),[]);

  useEffect(()=>{
    let alive = true;
    let timer;
    async function load(first) {
      try {
        const result = first ? await invoke('memory_list',{limit:PAGE,offset}) : await invoke('memory_status');
        if (!alive) return;
        if (first && offset && !result.items.length) {
          setOffset(offset - PAGE);
          return;
        }
        if (first) setList(result.items);
        const next = first ? result.status : result;
        setStatus(next);
        if (next.build_active) timer = setTimeout(()=>load(false),1200);
      } catch (e) {
        if (alive) notify(e.message);
      }
    }
    load(true);
    return ()=>{ alive=false; clearTimeout(timer); };
  },[offset,revision]);

  function submit(command,args) {
    return run(async()=>{
      try { return await invoke(command,args); }
      finally { reload(); }
    });
  }

  const progress = status.progress;
  const building = status.build_active || status.state === 'building';
  const count = status.counts?.items ?? snapshot.memory.items;
  return <>
    <Section title="长期回忆" help={RETRIEVE}>
      <Toggle label="在聊天中回忆旧事" value={status.enabled}
        onChange={enabled=>enabled
          ? dialog({title:'开启长期回忆',text:RETRIEVE,confirm:()=>submit('set_recall_enabled',{enabled})})
          : submit('set_recall_enabled',{enabled})}/>
      <Caption>{status.state === 'ready' ? '索引已就绪' : status.reason}</Caption>
      {!building && progress?.status === 'cancelled' && <Caption>上次建立已取消。</Caption>}
      {!building && progress?.status === 'error' &&
        <Caption>上次建立未完成。{progress.error}</Caption>}
      {building ? <>
        <Caption>正在建立索引 · {progress?.processed ?? 0} / {progress?.total ?? 0}</Caption>
        <Button label="取消建立" onPress={()=>submit('cancel_build_index')}/>
      </> : <Button disabled={!status.embedding_ready}
        label={status.index?.status === 'ready' ? '重新建立索引' : '建立索引'}
        onPress={()=>dialog({title:'确认建立个人索引',text:BUILD,action:'确认上传',
          confirm:()=>submit('start_build_index',{expected_profile_version:snapshot.profile.version})})}/>}
    </Section>
    <Section title={'个人记忆 · ' + count + ' 条'} help="删除会移除选中的个人记忆和对应检索条目，原始聊天与动态保留。">
      {count>PAGE && <View style={{flexDirection:'row',alignItems:'center',justifyContent:'space-between',flexWrap:'wrap'}}>
        <Button disabled={!offset} label="上一页" onPress={()=>setOffset(offset-PAGE)}/>
        <Caption>{1+offset/PAGE} / {Math.ceil(count/PAGE)}</Caption>
        <Button disabled={offset+PAGE>=count} label="下一页" onPress={()=>setOffset(offset+PAGE)}/>
      </View>}
      {list.map(item=><View key={item.id} style={{gap:6}}>
        <Caption>{item.local_time}　{item.title || item.kind}</Caption>
        <Caption>{item.content}</Caption>
        <Button label="删除这条记忆" danger inline disabled={building}
          onPress={()=>dialog({title:'删除这条记忆？', text:'操作不可撤销。原始聊天和动态将保留。',action:'删除',
            confirm:()=>submit('delete_memory',{item_id:item.id})})}/>
      </View>)}
      {!count && <Caption>还没有个人记忆</Caption>}
    </Section>
  </>;
}
