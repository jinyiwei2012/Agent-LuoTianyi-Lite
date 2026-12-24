import React, {useEffect, useState} from 'react';
import {ActivityIndicator, Image, Pressable, StyleSheet, Text, TextInput, View} from 'react-native';
import {invoke} from '../runtime';

const sources = {diary:'天依日记', system_notice:'系统通知', citywalk:'城市漫步', song_learned:'学会新歌'};
const replies = {pending:'天依稍后会来看', submitted:'回应结果尚未确认，不会自动重试',
  replied:'天依已回复', ignored:'天依选择不回应', failed:'回复生成失败'};
const author = row => ({user:'你',agent:'天依',system:'系统'}[row.author_type] || '未知作者');

export function localTime(raw) {
  const date = new Date(raw);
  if (Number.isNaN(date.valueOf())) return raw || '';
  const pad = v => String(v).padStart(2,'0');
  return date.getFullYear() + '-' + pad(date.getMonth()+1) + '-' + pad(date.getDate()) +
    ' ' + pad(date.getHours()) + ':' + pad(date.getMinutes());
}

function ReplyStatus({row,theme}) {
  if (row.author_type !== 'user' || row.read_only || !replies[row.reply_status]) return null;
  return <Text style={[s.hint,{color:row.reply_status==='failed' ? theme.danger : theme.muted}]}>
    {replies[row.reply_status]}
  </Text>;
}

function Thread({post,theme,revision,draft,change,send,submitting,preview}) {
  const [detail,setDetail] = useState(null);
  const [error,setError] = useState('');
  const [retry,setRetry] = useState(0);
  const [count,setCount] = useState(20);
  useEffect(()=>{
    let alive = true;
    setError('');
    invoke('moment_detail',{post_id:post.id})
      .then(result=>{if(alive) setDetail(result);})
      .catch(e=>{if(alive) setError(e.message);});
    return ()=>{alive=false;};
  },[post.id,post.comment_count,revision,retry]);

  if (error) return <Pressable onPress={()=>setRetry(n=>n+1)} style={s.button}>
    <Text style={{color:theme.danger}}>{error} · 重试</Text>
  </Pressable>;
  if (!detail) return <ActivityIndicator style={{marginTop:10}} color={theme.accent}/>;

  const allow = detail.allow_comment && detail.source_type!=='diary';
  const comments = detail.comments;
  const byId = new Map(comments.map(c=>[c.id,c]));
  const parent = byId.get(draft.parent);
  return <View style={[s.thread,{borderColor:theme.border}]}>
    {detail.images?.map((image,index)=>image?.uri
      ? <Pressable key={index} accessibilityRole="button" accessibilityLabel={'查看动态图片 '+(index+1)}
          onPress={()=>preview(image.uri)}>
          <Image resizeMode="cover" source={{uri:image.uri}} style={s.picture}/>
        </Pressable>
      : <Text key={index} style={{color:theme.muted}}>图片原件不可用</Text>)}
    {comments.length>count && <Pressable style={s.button} onPress={()=>setCount(n=>n+20)}>
      <Text style={{color:theme.accent}}>加载更早评论</Text>
    </Pressable>}
    {!comments.length && allow && <Text style={{color:theme.muted}}>还没有评论</Text>}
    {comments.slice(-count).map(item=>{
      const target = byId.get(item.parent_comment_id);
      return <View key={item.id} style={{gap:4}}>
        <View style={s.row}>
          <Text style={[s.commentAuthor,{color:theme.accent}]}>{author(item)}{target && ' 回复 '+author(target)}</Text>
          <Text style={{color:theme.muted,fontSize:12}}>{localTime(item.created_at)}</Text>
          {allow && <Pressable accessibilityRole="button" accessibilityLabel={'回复'+author(item)}
            hitSlop={7} disabled={submitting}
            onPress={()=>change({...draft,parent:item.id})}>
            <Text style={{color:theme.accent,fontWeight:'600'}}>回复</Text>
          </Pressable>}
        </View>
        <Text selectable style={[s.comment,{color:theme.text}]}>{item.content}</Text>
        <ReplyStatus row={item} theme={theme}/>
      </View>;
    })}
    {allow && parent && <View style={s.row}>
      <Text style={[s.commentAuthor,{color:theme.soft}]} numberOfLines={1}>回复{author(parent)}「{parent.content}」</Text>
      <Pressable accessibilityRole="button" disabled={submitting} onPress={()=>change({...draft,parent:null})}>
        <Text style={{color:theme.accent}}>取消回复</Text>
      </Pressable>
    </View>}
    {allow && <View style={[s.row,{alignItems:'flex-end'}]}>
      <TextInput accessibilityLabel="评论内容" style={[s.input,{backgroundColor:theme.root,borderColor:theme.border,color:theme.text}]}
        value={draft.text} onChangeText={text=>change({...draft,text})} multiline editable={!submitting}
        placeholder={parent ? '回复'+author(parent)+'…' : '写一条评论…'} placeholderTextColor={theme.muted}/>
      <Pressable accessibilityRole="button" accessibilityLabel="发送评论" onPress={send}
        disabled={submitting || !draft.text.trim()}
        style={[s.button,{backgroundColor:'#157da9',opacity:submitting || !draft.text.trim() ? 0.45 : 1}]}>
        <Text style={{color:'white',fontWeight:'700'}}>{submitting?'发送中':'发送'}</Text>
      </Pressable>
    </View>}
  </View>;
}

export default function Post({post,theme,avatar,expanded,toggle,...thread}) {
  const image = post.author_type==='agent' ? require('../chat/assets/tianyi_icon.png')
    : avatar ? {uri:avatar} : require('../chat/assets/user_icon.png');
  const allow = post.allow_comment && post.source_type!=='diary';
  const hasDetails = post.comment_count>0 || post.image_refs?.length>0;
  return <View style={[s.card,{backgroundColor:theme.surface,borderColor:theme.border}]}>
    <View style={s.row}>
      {post.author_type!=='system' && <Image style={s.avatar} source={image}/>}
      <View style={{flex:1}}>
        <Text style={[s.name,{color:theme.text}]}>{author(post)}</Text>
        <Text style={[s.hint,{color:theme.muted}]}>{sources[post.source_type] || '生活动态'}</Text>
      </View>
      <Text style={[s.date,{color:theme.muted}]}>{localTime(post.created_at)}</Text>
    </View>
    <Text selectable style={[s.content,{color:theme.text}]}>{post.content}</Text>
    <ReplyStatus row={post} theme={theme}/>
    {(allow || hasDetails) && <View style={[s.footer,{borderColor:theme.border}]}>
      <Pressable accessibilityRole="button" accessibilityState={{expanded}} onPress={toggle}
        style={[s.button,{backgroundColor:theme.card}]}>
        <Text style={{color:theme.accent,fontWeight:'600'}}>{expanded ? '收起' : [
          post.image_refs?.length ? '图片 '+post.image_refs.length : '',
          allow || post.comment_count ? '评论 '+post.comment_count : '',
        ].filter(Boolean).join(' · ')}</Text>
      </Pressable>
    </View>}
    {expanded && <Thread post={post} theme={theme} {...thread}/>}
  </View>;
}

// 沿用双端 DynamicsScreen 的头像、卡片、评论与输入区尺寸。
const s = StyleSheet.create({
  card:{borderWidth:1,borderRadius:8,paddingHorizontal:14,paddingTop:14,paddingBottom:10,
    shadowOpacity:0.06,shadowRadius:10,shadowOffset:{width:0,height:4},elevation:2},
  row:{flexDirection:'row',alignItems:'center',gap:10},
  avatar:{width:34,height:34,borderRadius:17},
  name:{fontSize:15,fontWeight:'700'},
  date:{maxWidth:118,fontSize:12,lineHeight:16,textAlign:'right'},
  hint:{fontSize:13,lineHeight:18,marginTop:3},
  content:{marginTop:12,fontSize:15,lineHeight:22},
  footer:{marginTop:12,paddingTop:10,borderTopWidth:1,flexDirection:'row'},
  thread:{marginTop:10,paddingTop:12,borderTopWidth:1,gap:12},
  commentAuthor:{flex:1,fontSize:14,fontWeight:'600'},
  comment:{fontSize:14,lineHeight:20,paddingLeft:2},
  input:{flex:1,minHeight:44,maxHeight:100,borderWidth:1,borderRadius:8,paddingHorizontal:12,paddingVertical:10,fontSize:15},
  button:{borderRadius:8,paddingHorizontal:14,paddingVertical:10,minHeight:44,alignItems:'center',justifyContent:'center'},
  picture:{width:100,height:100,borderRadius:8},
});
