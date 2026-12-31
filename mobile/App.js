import React,{useCallback,useEffect,useRef,useState} from 'react';
import {ActivityIndicator, AppState, BackHandler, Image, Keyboard, KeyboardAvoidingView, Modal, PanResponder,
  Pressable, ScrollView, StatusBar, StyleSheet, Text, View, useWindowDimensions} from 'react-native';
import {SafeAreaView,SafeAreaProvider} from 'react-native-safe-area-context';
import {MenuImageButton} from './MenuImageButton';
import {light,night} from './settings/controls';
import {attach,invoke,native,subscribe} from './runtime';
import Transfer from './Transfer';
import Chat from './chat/Chat';
import Stage from './Stage';
import Settings from './settings/Settings';
import Dynamics from './social/Dynamics';

function merge(current,updates){
  const byId=new Map(current.map(m=>[m.id,m]));
  updates.forEach(m=>byId.set(m.id,m));
  return [...byId.values()].sort((a,b)=>a.seq-b.seq);
}

function Shell(){
  const {width,height}=useWindowDimensions();
  const web=useRef(null);
  const [page,setPage]=useState('home');
  const [initial,setInitial]=useState(null);
  const [drawer,show]=useState(false);
  const [dark,setDark]=useState(()=>native.theme());
  const [data,setData]=useState(null);
  const [messages,setMessages]=useState([]);
  const [more,setMore]=useState(false);
  const [error,notify]=useState('');
  const [round,setRound]=useState(null);
  const [thinking,setThinking]=useState(false);
  const [playing,setPlaying]=useState(null);
  const [playId,setPlayId]=useState(null);
  function audio(p) {
    setPlaying(p.message_id);
    setPlayId(p.play_id);
    setLyrics(p.lyrics);
    web.current?.injectJavaScript('window.setMouthOpenY?.(' + (p.level || -1) + ');true;');
  }
  const [lyrics,setLyrics]=useState('');
  const [keyboard,setKeyboard]=useState(0);
  const version=useRef('');
  const revision=useRef(0);
  const cacheRevision=useRef(0);
  const invalidateSpeech=(rows,retained=new Set())=>rows.map(row=>row.replay && !retained.has(row.id) && !row.media?.mime_type?.startsWith('audio/')
    ? {...row,replay:false} : row);
  const snapshot=data?.snapshot;
  const bg=dark?'#151c24':'#f2f8fc',fg=dark?'#eaf2ff':'#193551';
  const menuTheme={...(dark?night:light),name:dark?'dark':'light',accent:'#66CCFF'};
  const refresh=useCallback(()=>attach(),[]);
  const close=()=>setPage('home');
  const navigate=target=>{Keyboard.dismiss();show(false);setPage(target);};
  const fail=e=>notify(e.message);

  useEffect(()=>{
    const subscription=subscribe(({type,payload:p})=>{
      if(type==='snapshot'){
        const changed=version.current!==p.profile_version;
        version.current=p.profile_version;
        audio(p.snapshot.audio);
        setRound(p.snapshot.active_round);
        setData({...p,snapshot:{...p.snapshot,moments_revision:revision.current}});
        const cleared=cacheRevision.current!==p.cache_revision;
        cacheRevision.current=p.cache_revision;
        setMessages(old=>merge(changed?[]:cleared?invalidateSpeech(old):old,p.snapshot.history.messages));
        if(changed){setMore(p.snapshot.history.has_more);setThinking(false);}
      } else if (type==='cache.cleared'){
        cacheRevision.current++;
        const retained=new Set(p.retained_ids||[]);
        setMessages(old=>invalidateSpeech(old,retained));
      } else if (type==='audio'){
        audio(p);
      } else if(['message.accepted','message.updated','present_segment'].includes(type)){
        setMessages(old=>merge(old,[p.message]));
        if(type==='present_segment')setThinking(false);
      } else if(type==='chat.state'){
        setThinking(p.state==='thinking');
        setRound(prev=>p.state==='thinking'?p.round_id:prev===p.round_id?null:prev);
      }
      else if(type==='round_finished')setThinking(false);
      else if(type==='failure'||type.endsWith('.error'))notify(p.error || '操作失败');
      else if(['memory.index_updated','memory.index_error','moments.updated','moments.unread','dynamics.checked'].includes(type)){
        if(type==='memory.index_error')notify(p.error || '索引建立失败');
        if (p.reason!=='read' && !type.startsWith('memory.'))revision.current++;
        attach().catch(fail);
      }
      if(p.expression_id)web.current?.injectJavaScript('window.setExpression?.('+JSON.stringify(p.expression_id)+');true;');
    });
    const active=AppState.addEventListener('change',state=>{if(state==='active')attach().catch(fail);});
    const shown=Keyboard.addListener('keyboardDidShow',e=>setKeyboard(e.endCoordinates.height));
    const hidden=Keyboard.addListener('keyboardDidHide',()=>setKeyboard(0));
    return ()=>{subscription();active.remove();shown.remove();hidden.remove();};
  },[]);
  useEffect(()=>{if(!error)return;const timer=setTimeout(()=>notify(''),5400);return ()=>clearTimeout(timer);},[error]);
  const swipe=useRef(PanResponder.create({
    onMoveShouldSetPanResponder:(_,g)=>g.dx < -14 && Math.abs(g.dy)<Math.abs(g.dx),
    onPanResponderRelease:(_,g)=>{if(g.dx < -32)show(false);}
  })).current;

  async function pickImage(){
    await invoke('input_state',{state:'picker_open'});
    let sent=false;
    try {
      const file=await native.pick('image','');
      if(file){await invoke('send_image',{file});sent=true;}
    } finally {if(!sent)await invoke('input_state',{state:'picker_cancel'});}
  }
  async function pickAvatar(){
    const file=await native.pick('avatar','');
    if(file)await invoke('set_avatar',{file});
  }
  async function older(){
    const before_seq=messages[0]?.seq;
    if(!before_seq)return;
    const result=await invoke('history_page',{before_seq});
    setMessages(old=>merge(old,result.messages));
    setMore(result.has_more);
  }
  const common={snapshot,dark,notify,close,refresh};
  return <SafeAreaView edges={['top','left','right']} style={[s.fill,{backgroundColor:bg}]}>
    <StatusBar barStyle={dark?'light-content':'dark-content'}/>
    <KeyboardAvoidingView style={s.fill} behavior="height">
      {!data ? <ActivityIndicator style={s.fill}/> : !data.created ? <View style={s.welcome}>
        <Image source={require('./chat/assets/tianyi_icon.png')} style={{width:88,height:88,borderRadius:44}}/>
        <Text style={{fontSize:27,color:fg,fontWeight:'700'}}>你好，我是洛天依</Text>
        <Text style={{color:fg,fontSize:15}}>聊天和记忆保存在这台设备上</Text>
        <Pressable onPress={()=>invoke('create_profile').then(refresh).catch(fail)} style={s.main}>
          <Text style={{color:'white',fontSize:17}}>新建本机档案</Text></Pressable>
        {[['upstream','导入双端备份'],['lite','恢复 Lite 备份']].map(([kind,label])=>
          <Pressable key={kind} onPress={()=>{setInitial(kind);navigate('transfer');}} style={{padding:9}}>
            <Text style={{color:dark?'#90ddff':'#1672a5',fontSize:16}}>{label}</Text></Pressable>)}
      </View> : <>
        <Stage web={web} notify={notify} dark={dark} thinking={thinking} unread={snapshot.moments_unread}
          height={keyboard?Math.max(90,(height-keyboard)*0.32):height*0.4} open={()=>{Keyboard.dismiss();show(true);}} lyrics={lyrics}/>
        {page==='home' && !!round && snapshot.settings.auto_read && <Pressable accessibilityRole="button"
          style={{position:'absolute',zIndex:2,top:12,right:12,padding:9,borderRadius:19,backgroundColor:'#fff'}}
          onPress={()=>invoke('silence_round',{round_id:round}).then(()=>setRound(null)).catch(fail)}>
          <Text style={{color:'#18445c'}}>停止朗读</Text>
        </Pressable>}
        <Chat key={data.profile_version} {...common} messages={messages} hasMore={more} loadMore={older}
          pickImage={pickImage} openSettings={()=>navigate('settings')} playing={playing}
          replay={item=>invoke('replay',{message_id:item.id})} stop={()=>invoke('stop_playback',{play_id:playId})}/>
        <Modal transparent visible={drawer} onRequestClose={()=>show(false)} animationType="fade">
          <Pressable style={[StyleSheet.absoluteFill,{backgroundColor:'#0005'}]} onPress={()=>show(false)}/>
          <SafeAreaView {...swipe.panHandlers} style={{height:'100%',width:Math.round(width*0.38),backgroundColor:menuTheme.surface,
              borderRightWidth:1,borderRightColor:menuTheme.border}}>
            <ScrollView contentContainerStyle={{paddingHorizontal:12,paddingTop:18}}>
              <Pressable style={{alignItems:'center',gap:10,paddingBottom:18}} onPress={()=>navigate('settings')}>
                <Image style={{width:66,height:66,borderRadius:33}} source={snapshot.avatar.uri?{uri:snapshot.avatar.uri}:require('./chat/assets/user_icon.png')}/>
                <Text style={{color:menuTheme.text,fontWeight:'600',fontSize:17}}>{snapshot.preferences.address||'本机档案'}</Text>
              </Pressable>
              <View style={{height:1,marginBottom:16,backgroundColor:menuTheme.border}}/>
              <MenuImageButton kind="dynamics" label="动态" theme={menuTheme} badge={snapshot.moments_unread}
                onPress={()=>navigate('social')}/>
              <MenuImageButton kind="settings" label="设置" theme={menuTheme} onPress={()=>navigate('settings')}/>
            </ScrollView>
          </SafeAreaView>
        </Modal>
      </>}
      {page==='transfer' && <View style={[StyleSheet.absoluteFill,{backgroundColor:bg}]}>
        <Transfer {...common} initial={initial} close={done=>{setInitial(null);navigate(done||initial?'home':'settings');}}/>
      </View>}
      {page==='social' && <View style={[StyleSheet.absoluteFill,{backgroundColor:bg}]}>
        <Dynamics {...common}/>
      </View>}
      {page==='settings' && <View style={[StyleSheet.absoluteFill,{backgroundColor:bg}]}>
        <Settings {...common} onDark={value=>{native.setTheme(value);setDark(value);}} pickAvatar={pickAvatar} openTransfer={()=>navigate('transfer')}/>
      </View>}
      {!!error && <Pressable onPress={()=>{notify('');if(!data)refresh().catch(fail);}} style={s.notice}>
        <Text style={{color:'white'}}>{error}</Text></Pressable>}
    </KeyboardAvoidingView>
  </SafeAreaView>;
}

export default function App(){return <SafeAreaProvider><Shell/></SafeAreaProvider>;}
const s=StyleSheet.create({fill:{flex:1},welcome:{flex:1,alignItems:'center',justifyContent:'center',gap:21},
  main:{backgroundColor:'#1475a4',borderRadius:18,paddingHorizontal:48,paddingVertical:15},
  notice:{position:'absolute',left:20,right:20,top:12,borderRadius:14,padding:16,backgroundColor:'#263848f0'}});
