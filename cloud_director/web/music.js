const $=id=>document.getElementById(id);

export function installMusic({request,onSubmitted}){
 let loaded,profiles=[],busy=false,submitted=false;
 const status=$('music-local-status'),pack=$('music-pack'),profile=$('music-profile'),reference=$('music-reference');
 function sync(){
   const cover=loaded?.song.mode==='cover';
   $('music-reference-zone').hidden=!cover;
   $('music-preview').hidden=!loaded;
   pack.disabled=busy;
   profile.disabled=busy||!loaded||!profiles.length;
   reference.disabled=busy;
   $('music-run').disabled=busy||!loaded||!profile.value||submitted||(cover&&!reference.files.length);
   const selected=profiles.find(p=>p.id===profile.value);
   $('music-duration').textContent=loaded?'目标 '+loaded.song.durationSec+' 秒'+(selected&&!selected.duration?' · 此工作流不采用时长参数':''):'';
 }
 pack.addEventListener('change',async()=>{
   if(!pack.files.length||busy)return;
   const file=pack.files[0];busy=true;loaded=null;submitted=false;reference.value='';profile.replaceChildren();sync();
   status.textContent='正在读取音乐包…';
   try{
     if(file.size>1048576)throw Error('音乐包不能超过 1 MiB。');
     const [payload,catalog]=await Promise.all([request('/api/music/import',{method:'POST',body:file}),request('/api/music/profiles')]);
     loaded=payload;
     profiles=catalog.profiles.filter(item=>item.mode===loaded.song.mode);
     profile.replaceChildren(...profiles.map(p=>new Option(p.label,p.id)));
     $('music-song-title').textContent=loaded.song.title;
     $('music-song-mode').textContent=loaded.song.mode==='cover'?'翻唱':'原创';
     $('music-style').textContent=loaded.song.style;
     $('music-lyrics').textContent=loaded.song.lyrics;
     status.textContent=profiles.length?'已导入，确认参数后再运行。':'没有匹配的本地工作流。';
   }catch(error){status.textContent=error.message;pack.value='';}
   finally{busy=false;sync();}
 });
 profile.addEventListener('change',()=>{submitted=false;sync();});
 reference.addEventListener('change',()=>{submitted=false;sync();});
 $('music-run').addEventListener('click',async()=>{
   if(busy||!loaded||submitted||!profile.value)return;
   busy=true;sync();
   status.textContent='正在校验模型和节点，提交到本地 ComfyUI…';
   try{
     const form=new FormData();
     form.append('request',JSON.stringify({id:loaded.id,profileId:profile.value}));
     if(loaded.song.mode==='cover'){
       const file=reference.files[0];
       if(!file||file.size>96*1024*1024)throw Error('请选择不超过 96 MiB 的本地原曲。');
       form.append('original',file);
     }
     await request('/api/music/run',{method:'POST',body:form,timeout:0});
     status.textContent='已提交。请在生成结果中查看真实状态；重新选择音乐包可以再生成一次。';
     submitted=true;
     pack.value='';
     onSubmitted();
   }catch(error){status.textContent=error.message;}
   finally{busy=false;sync();}
 });
 sync();
}
