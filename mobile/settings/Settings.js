import React, {useEffect, useRef, useState} from 'react';
import {
  ActivityIndicator, BackHandler, Image, Keyboard, Pressable, ScrollView, StyleSheet, Text, View,
} from 'react-native';
import {invoke} from '../runtime';
import {Button, Caption, Choices, Field, InfoDialog, Section, SettingsContext,
  Toggle, light, night, styles, useSettings} from './controls';
import Models from './Models';
import Memory from './Memory';

const titles = {
  models:'模型与朗读', display:'显示', preferences:'偏好设置', memory:'长期记忆',
  cache:'运行与缓存', transfer:'聊天和记忆迁移', help:'使用说明',
};

function Identity() {
  const {snapshot, theme, busy, pickAvatar} = useSettings();
  const uri = snapshot.avatar.uri;
  return <View style={[styles.row,{paddingVertical:20,gap:14}]}>
    <Pressable accessibilityRole="button" accessibilityLabel="更换头像" onPress={pickAvatar} disabled={busy}>
      <Image style={{width:56,height:56,borderRadius:28}} accessibilityLabel="用户头像"
        source={uri ? {uri} : require('../chat/assets/user_icon.png')}/>
    </Pressable>
    <Text style={{flex:1,fontSize:20,fontWeight:'700',color:theme.text}}>{snapshot.preferences.address || '本机档案'}</Text>
  </View>;
}

function Overview({open}) {
  const {theme} = useSettings();
  return <>
    <Identity/>
    <View style={{backgroundColor:theme.card,borderRadius:16,overflow:'hidden'}}>
      {Object.entries(titles).map(([id,title],index)=>
        <Pressable key={id} accessibilityRole="button" accessibilityLabel={title}
          style={({pressed})=>[local.entry,{
            borderTopWidth:index ? StyleSheet.hairlineWidth : 0, borderColor:theme.border,
            backgroundColor:pressed ? theme.selected : theme.card,
          }]} onPress={()=>open(id)}>
          <Text style={{fontSize:16,flex:1,color:theme.text}}>{title}</Text>
          <Text accessibilityElementsHidden style={{fontSize:24,color:theme.muted}}>›</Text>
        </Pressable>)}
    </View>
  </>;
}

function Display() {
  const {snapshot, dark, onDark, pickAvatar, run, dialog} = useSettings();
  return <>
    <Identity/>
    <View style={styles.wrap}>
      <Button label="更换头像" onPress={pickAvatar}/>
      {snapshot.avatar.configured && <Button label="恢复默认头像" inline onPress={()=>dialog({
        title:'恢复默认头像',text:'当前头像将替换为默认头像。',confirm:()=>run(()=>invoke('reset_avatar')),
      })}/>}
    </View>
    <Section title="颜色模式">
      <Choices value={dark} onChange={onDark} choices={[[false,'浅色'],[true,'深色']]}/>
    </Section>
  </>;
}

const fields = [
  ['relationship','关系','自由填写你们的关系',['朋友','知己','偶像','搭档','家人']],
  ['address','称呼','希望天依怎样称呼你'],
  ['expression','表达风格','希望天依怎样说话',['活泼可爱','温柔可人','文静恬淡']],
  ['personality','性格特点','例如温柔、耐心、善解人意'],
  ['background','补充背景','补充双方的相处背景'],
];

function Preferences() {
  const {snapshot, run} = useSettings();
  const [values,setValues] = useState(snapshot.preferences);
  return <Section title="和天依的相处模式"
    help="可选预设，也可直接填写，不限关系类型。每项最多 400 字，留空使用默认设定。保存后从下一次聊天、主动发言、动态回复及日记生成生效。">
    {fields.map(([key,label,placeholder,presets])=>{
      const change = text => setValues(old=>({...old,[key]:text}));
      return <View key={key} style={{gap:8}}>
        <Field label={label} value={values[key] || ''} onChangeText={change} placeholder={placeholder}
          multiline={key==='background' || key==='personality'}/>
        {presets && <Choices choices={presets.map(p=>[p,p])} value={values[key]} onChange={change}/>}
      </View>;
    })}
    <Button primary label="保存偏好" onPress={()=>run(async()=>{
      const saved = await invoke('save_preferences',{patch:values});
      setValues(saved);
      return '偏好已保存';
    })}/>
  </Section>;
}

function Operations() {
  const {run,snapshot,dialog,notify} = useSettings();
  const [size,setSize] = useState(null);
  useEffect(()=>{
    let alive = true;
    invoke('cache_size').then(n=>{if (alive) setSize(n);}).catch(e=>{if (alive) notify(e.message);});
    return ()=>{alive=false;};
  },[]);
  const proactive = enabled=>run(()=>invoke('set_proactive',{enabled}));
  return <>
    <Section title="程序运行" help="前台互动后，天依可以主动延续话题。切到后台或锁屏后暂停新模型调用，并停止当前播放。">
      <Toggle label="允许天依主动发言" value={snapshot.settings.proactive_enabled}
        onChange={enabled=>enabled ? dialog({
          title:'允许主动发言',text:'天依会在前台自动调用模型，可能产生费用。',confirm:()=>proactive(true),
        }) : proactive(false)}/>
    </Section>
    <Section title="本机缓存" help="清除临时数据和合成语音缓存，保留聊天、原图、旧录音、记忆和动态。已清理的语音不会自动付费重新合成。">
      <Caption>{size===null ? '正在计算…' : (size/1048576).toFixed(2)+' MB'}</Caption>
      <Button label="清理缓存" disabled={!size} onPress={()=>dialog({
        title:'清理本机缓存',text:'清理后，已缓存的合成语音将无法重播。保留历史文字、原图、导入的录音和个人记忆。',action:'清理',
        confirm:()=>run(async()=>{
          const {failed} = await invoke('clear_cache');
          setSize(await invoke('cache_size'));
          if (failed) throw new Error('有 '+failed+' 个缓存文件无法删除，请稍后重试。');
        }),
      })}/>
    </Section>
  </>;
}

function Help() {
  return <>
    <Section title="首次使用">
      <Caption>在「模型与朗读」填写自己的百炼北京地域密钥，或在详细配置里分别设置模型。未配置时仍可查阅本机历史、触摸天依。</Caption>
    </Section>
    <Section title="对话与播放">
      <Caption>连续发送文字或图片，天依会等你输入完再回答。点击完整语音旁的播放按钮可以重播。新的正式回复会打断历史重播。</Caption>
    </Section>
    <Section title="记忆与迁移">
      <Caption>在「长期记忆」管理回忆及索引。双端版完整个人包只能导入到空档案。Lite 整档恢复会替换当前档案，请提前备份。</Caption>
    </Section>
    <Section title="隐私与费用">
      <Caption>聊天、图片、候选记忆、动态和台词会按已启用用途发给对应服务商。请保管好个人备份，模型费用由服务商结算。退出到后台前已发出的请求仍可能计费。</Caption>
    </Section>
  </>;
}

export default function Settings(props) {
  const {close,dark,notify,refresh,openTransfer,pickAvatar} = props;
  const theme = dark ? night : light;
  const [page,setPage] = useState(null);
  const [dialog,setDialog] = useState(null);
  const [busy,setBusy] = useState(false);
  const [message,setMessage] = useState('');
  const locked = useRef(false);
  function back() {
    if (locked.current) return true;
    if (page) {
      setMessage('');
      setPage(null);
    } else close();
    return true;
  }
  useEffect(()=>{
    const sub = BackHandler.addEventListener('hardwareBackPress',back);
    return ()=>sub.remove();
  },[page,close]);

  async function run(action) {
    if (locked.current) return;
    locked.current = true;
    setBusy(true);
    setMessage('');
    Keyboard.dismiss();
    try {
      const result = await action();
      if (typeof result === 'string') setMessage(result);
    } catch(e) {
      notify(e.message);
    } finally {
      // 一键配置可能已写入模型，随后仅音色初始化失败。始终重新读取真实状态。
      try { await refresh(); }
      catch(e) { notify(e.message); }
      locked.current = false;
      setBusy(false);
    }
  }
  return <SettingsContext.Provider value={{...props, theme, run, busy, pickAvatar:()=>run(pickAvatar),
    dialog:data=>{Keyboard.dismiss(); setDialog(data);}}}>
    <View style={{flex:1,backgroundColor:theme.root}} accessibilityViewIsModal>
      <View style={[local.bar,{backgroundColor:theme.surface,borderColor:theme.border}]}>
        <Pressable accessibilityRole="button" accessibilityLabel="返回" style={local.back} disabled={busy} onPress={back}>
          <Text style={{color:dark ? theme.accent : '#3299cd',fontSize:16,fontWeight:'600'}}>返回</Text>
        </Pressable>
        <Text accessibilityRole="header" style={[local.title,{color:theme.text}]}>{titles[page] || '设置'}</Text>
        <View style={local.back}>{busy && <ActivityIndicator color={theme.accent}/>}</View>
      </View>
      {!!message && <View style={{paddingHorizontal:20,paddingVertical:8,backgroundColor:theme.selected}}>
        <Text accessibilityLiveRegion="polite" style={{fontSize:15,color:theme.accent}}>{message}</Text>
      </View>}
      <ScrollView key={page || 'settings'} keyboardShouldPersistTaps="handled" contentContainerStyle={local.body}>
        {!page && <Overview open={key=>{if(key === 'transfer') openTransfer(); else setPage(key);}}/>}
        {page==='models' && <Models/>}
        {page==='preferences' && <Preferences/>}
        {page==='memory' && <Memory/>}
        {page==='display' && <Display/>}
        {page==='cache' && <Operations/>}
        {page==='help' && <Help/>}
      </ScrollView>
      <InfoDialog data={dialog} hide={()=>setDialog(null)}/>
    </View>
  </SettingsContext.Provider>;
}

const local = StyleSheet.create({
  body:{paddingHorizontal:20,paddingBottom:32},
  bar:{flexDirection:'row',alignItems:'center',paddingHorizontal:16,paddingVertical:8,borderBottomWidth:1,gap:8},
  back:{minWidth:64,minHeight:44,justifyContent:'center'},
  title:{flex:1,textAlign:'center',fontSize:17,fontWeight:'700'},
  entry:{minHeight:58,paddingHorizontal:18,paddingVertical:16,flexDirection:'row',alignItems:'center',gap:12},
});
