import React,{useEffect,useRef,useState} from 'react';
import {ActivityIndicator, BackHandler, Pressable, ScrollView, Text, View} from 'react-native';
import {invoke,native} from './runtime';

const labels={files:'文件',media:'媒体',conversations:'对话',dynamic_posts:'动态',dynamic_comments:'评论',
  memories:'记忆',memory_objects:'记忆对象',call_sessions:'通话记录',chat_rounds:'对话轮次',contexts:'上下文'};

export default function Transfer({dark,snapshot,notify,refresh,close,initial}){
  const [preview,setPreview]=useState(null);
  const [calls,setCalls]=useState(null);
  const [busy,setBusy]=useState(false);
  const [hint,setHint]=useState('');
  const lock=useRef(false);
  const text=dark?'#f2f7ff':'#183550', card=dark?'#253548':'white';
  async function run(work){
    if(lock.current)return;
    lock.current=true;
    setBusy(true); setHint('');
    try {await work();}
    catch(e){notify(e.message);}
    finally{lock.current=false;setBusy(false);}
  }
  function back(){
    if(lock.current)return true;
    if(preview)run(async()=>{await invoke('discard_preview',{preview_id:preview.preview_id});setPreview(null);});
    else if(calls)setCalls(null);
    else close();
    return true;
  }
  useEffect(()=>{
    const handler=BackHandler.addEventListener('hardwareBackPress',back);
    return ()=>handler.remove();
  });
  function open(kind){
    return run(async()=>{
      const selected=await native.pick('archive','');
      if(!selected)return;
      const file=typeof selected==='string'?selected:selected.file;
      const result=await invoke('preview_archive',{kind,file});
      setPreview({...result,displayName:selected.displayName});
    });
  }
  useEffect(()=>{if(initial)open(initial);},[]);
  const confirm=()=>run(async()=>{
    const {preview_id,kind}=preview;
    setPreview(null);
    await invoke('commit_archive',{preview_id,confirm_replace:kind==='lite'});
    await refresh();
    close(true);
  });
  const backup=()=>run(async()=>{
    const result=await invoke('backup');
    if(await native.pick('backup',result.export))setHint('备份已保存并校验。');
  });
  function records(offset){
    run(async()=>{
      const next=await invoke('call_records',{offset,limit:30});
      setCalls({...next,offset});
    });
  }
  const line=(value,title=false)=><Text style={{fontSize:title?18:15,fontWeight:title?'700':'400',
    lineHeight:24,color:text}}>{value}</Text>;
  const button=(title,onPress,danger=false)=><Pressable accessibilityRole="button" disabled={busy}
    onPress={onPress} style={{padding:16,backgroundColor:card,borderRadius:14,opacity:busy?0.5:1}}>
    <Text style={{color:danger?'#d74c5d':dark?'#8fe5ff':'#086b95',fontWeight:'600',fontSize:16}}>{title}</Text>
  </Pressable>;
  return <>
    <View style={{backgroundColor:card,alignItems:'center',flexDirection:'row',height:56}}>
      <Pressable onPress={back} style={{padding:15}}>{line('返回')}</Pressable>
      <View style={{flex:1,alignItems:'center'}}>{line(calls?'通话记录（只读）':preview?'确认迁移':'聊天和记忆迁移',true)}</View>
      <View style={{width:60}}>{busy&&<ActivityIndicator/>}</View>
    </View>
    <ScrollView contentContainerStyle={{padding:20,gap:14,paddingBottom:60}}>
      {preview?<>{line(preview.kind==='lite'?'Lite 整档恢复':'双端完整个人备份',true)}
        {line('来源文件 '+(preview.displayName||'未提供文件名'))}
        {line(Object.entries(preview.counts).map(([k,v])=>(labels[k]||k)+' '+v).join('　'))}
        {line('缺失媒体 '+preview.media_missing+' 项')}
        {!!preview.exported_at && line('导出时间 '+preview.exported_at)}
        {(preview.warnings||[]).map((w,i)=><View key={i}>{line(String(w))}</View>)}
        {preview.kind==='lite'?<>
          {line('恢复会替换当前整份档案，请先备份。即使在本机恢复，也要重新配置模型密钥和音色，按需重新授权朗读、主动发言和长期回忆，确认后重建索引。')}
          {button('确认替换当前档案',confirm,true)}
        </>:<>
          {line('仅能向空档案导入一次。旧通话为只读记录，已有动态不会触发追评。')}
          {button('确认导入',confirm)}
        </>}
        {button('取消',back)}
      </>:calls?<>{!calls.total&&line('还没有通话记录')}
        {calls.items.map((c,i)=><View key={c.id||i} style={{padding:14,borderRadius:12,backgroundColor:card}}>
          {line(c.started_at)}{line(c.summary||c.result||'无摘要')}</View>)}
        {calls.offset>0&&button('上一页',()=>records(calls.offset-30))}
        {calls.has_more&&button('下一页',()=>records(calls.offset+30))}
      </>:<>
        {line('备份含个人聊天、记忆和媒体原件。请保存到可信位置。密钥、缓存和检索索引不导出。')}
        {!initial&&button('导出 Lite 备份',backup)}
        {button('恢复 Lite 备份',()=>open('lite'))}
        {snapshot.profile.import_available?button('导入双端备份',()=>open('upstream')):line('双端完整备份只可导入空档案。')}
        {!initial&&button('查看旧通话记录',()=>records(0))}
        {!!hint&&line(hint)}
      </>}
    </ScrollView>
  </>;
}
