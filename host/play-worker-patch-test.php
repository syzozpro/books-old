<?php
declare(strict_types=1);
require __DIR__.'/play-catalog-write.php';require __DIR__.'/update-envelope.php';require __DIR__.'/detail-read.php';
$d=catalog_v2_db();$package='com.pipeline.test'.bin2hex(random_bytes(8));$now=time();
function check(bool $ok,string $message):void{if(!$ok)throw new RuntimeException($message);}
function getRow(PDO $d,int $id):array{$q=$d->prepare('SELECT g.*,rs.source store_release_source,x.description,x.icon,x.card_image,m.installs,m.rating,m.rating_count FROM games g JOIN game_details x ON x.game_id=g.id JOIN game_metrics m ON m.game_id=g.id LEFT JOIN play_release_sources rs ON rs.game_id=g.id WHERE g.id=?');$q->execute([$id]);return $q->fetch();}
$make=function(int $at,string $title='First title')use($package){return ['metadata'=>['package_name'=>$package,'title'=>$title,'developer'=>'First developer','icon_url'=>'https://example.com/icon.png'],'categories'=>['GAME_PUZZLE'],'commerce'=>['is_free'=>1,'ads_supported'=>1,'iap'=>0],'play'=>['package'=>$package,'checked_at'=>$at,'source'=>'Google Play · US','install_count'=>100,'rating'=>4.2,'rating_count'=>11,'release_ts'=>1577836800,'category'=>'Puzzle','screenshots'=>['https://example.com/first.png'],'video'=>'https://example.com/first.mp4']];};
$d->beginTransaction();
try{
 $first=$make($now-200);$first['play']['appstorespy_check']=['state'=>'retry','reason'=>'budget','checked_at'=>$now-200];$result=v2_apply_update_payload(['schema'=>1,'kind'=>'google_play','details_mode'=>'worker_patch','records'=>[$package=>$first]]);check($result['created']===1,'New game not created');
 $q=$d->prepare('SELECT id FROM games WHERE package=?');$q->execute([$package]);$id=(int)$q->fetchColumn();$g=getRow($d,$id);check($g['description']===null,'Worker invented description');
 $q=$d->prepare('SELECT state,reason FROM play_appstorespy_checks WHERE game_id=?');$q->execute([$id]);check($q->fetch()===['state'=>'retry','reason'=>'budget'],'Bulk preferred-source failure not queued beside Google date');
 $detail=v2_detail($package);check(in_array('play',$detail['_refresh_parts']??[],true),'New game cannot fetch description on site');
 check($detail['play']['checked_at']===null,'Worker falsified description freshness');check($detail['play']['screenshots']===['https://example.com/first.png'],'New screenshots missing');
 $site=$first['play']+['description'=>'Original site description','release_date'=>'Jan 1, 2020','publisher_url'=>null,'install_display'=>'100+'];$site['checked_at']=$now-180;v2_save_play($id,$site,null,true);
 $update=$make($now-100,'Renamed game');$update['metadata']['developer']='Renamed developer';$update['metadata']['icon_url']='https://example.com/replaced-icon.png';$update['play']['header_image']='https://example.com/header.png';$update['play']['screenshots']=['https://example.com/replaced.png'];$update['play']['rating_count']=27;$update['play']['install_count']=150;
 v2_apply_play_catalog_batch([$package=>$update],null,true);$g=getRow($d,$id);$detail=v2_detail($package);
 check($g['title']==='Renamed game'&&$g['developer']==='Renamed developer','Rename missing');check($g['description']==='Original site description','Description overwritten');check($g['card_image']==='https://example.com/header.png','Header not updated');check($detail['play']['checked_at']===$now-180,'Description freshness advanced by worker');check((int)$g['rating_count']===27&&(int)$g['installs']===150,'Counts not updated');
 $replay=v2_apply_play_catalog_batch([$package=>$update],null,true);check($replay['metadata_updated']===0&&$replay['history']['skipped_games']===1,'Replay duplicated update');
 $lateSite=$site;$lateSite['checked_at']=$now-120;$lateSite['description']='New site description';$lateSite['screenshots']=['https://example.com/stale.png'];v2_save_play($id,$lateSite,null,true);
 check(v2_detail($package)['play']['screenshots']===['https://example.com/replaced.png'],'Older site media overwrote worker');check(getRow($d,$id)['description']==='New site description','Independent description update lost');
 $newSite=$site;$newSite['checked_at']=$now-50;$newSite['screenshots']=['https://example.com/new-site.png','https://example.com/new-site.png'];v2_save_play($id,$newSite,null,true);$q=$d->prepare("SELECT COUNT(*) FROM game_media WHERE game_id=? AND source='play' AND kind='screenshot'");$q->execute([$id]);check((int)$q->fetchColumn()===1,'Site writer stored duplicate screenshots');
 $lateWorker=$make($now-80);v2_apply_play_catalog_batch([$package=>$lateWorker],null,true);check(v2_detail($package)['play']['screenshots']===['https://example.com/new-site.png'],'Older worker media overwrote site');
 $partial=$make($now-40);foreach(['screenshots','video','install_count','rating','rating_count','release_ts'] as $key)unset($partial['play'][$key]);v2_apply_play_catalog_batch([$package=>$partial],null,true);
 check(v2_detail($package)['play']['screenshots']===['https://example.com/new-site.png'],'Absent screenshots cleared media');check((int)getRow($d,$id)['installs']===100,'Absent installs changed count');
 $empty=$partial;$empty['play']['checked_at']=$now-30;$empty['play']['screenshots']=[];$empty['play']['video']=null;v2_apply_play_catalog_batch([$package=>$empty],null,true);check(v2_detail($package)['play']['screenshots']===[]&&v2_detail($package)['play']['video']===null,'Explicit media removals failed');
 try{v2_apply_update_payload(['schema'=>1,'kind'=>'google_play','details_mode'=>'invalid','records'=>[$package=>$partial]]);throw new RuntimeException('Invalid details mode accepted');}catch(InvalidArgumentException $expected){}
 $before=getRow($d,$id);try{v2_apply_play_catalog_batch([$package=>['availability'=>'removed','checked_at'=>$now-20]],null,true);throw new RuntimeException('Single-country worker removal accepted');}catch(InvalidArgumentException $expected){}
 $config=json_decode(file_get_contents(__DIR__.'/play-release-regions.json'),true);$markets=[];foreach(['US'] as $code)$markets[$code]=['state'=>'not_found','checked_at'=>$now-20];
 $removal=['availability'=>'removed','checked_at'=>$now-20,'evidence'=>'play_rpc_not_found','country_availability'=>['schema'=>1,'package'=>$package,'version'=>$config['source_version'],'scope'=>'US','markets'=>$markets]];
 v2_apply_play_catalog_batch([$package=>$removal],null,true);$removed=getRow($d,$id);check($removed['availability']==='removed'&&$removed['installs']===$before['installs']&&$removed['rating']===$before['rating'],'Removal erased saved metrics');
 $relisted=$partial;$relisted['play']['checked_at']=$now-10;v2_apply_play_catalog_batch([$package=>$relisted],null,true);check(getRow($d,$id)['availability']==='live','Relisting failed');
 check(getRow($d,$id)['country_availability']===null,'Relisting retained old removal proof');
 $foreign=$partial;$foreign['play']['checked_at']=$now-9;$foreign['play']['rating']=4.7;$foreign['play']['rating_count']=29;$foreign['play']['source']='Google Play · GB';$foreign['storefront']='GB';$foreign['country_availability']=['schema'=>1,'package'=>$package,'version'=>$config['source_version'],'markets'=>['GB'=>['state'=>'live','checked_at'=>$now-9]]];
 v2_apply_play_catalog_batch([$package=>$foreign],null,true);$scope=$d->prepare('SELECT rating_scope FROM game_metrics WHERE game_id=?');$scope->execute([$id]);check($scope->fetchColumn()==='GB','Foreign rating mislabeled US');
 $sparse=v2_update_play_metrics($id,['checked_at'=>$now-8,'rating_scope'=>'IN','rating_count'=>1000]);check(!in_array('rating_count',$sparse['applied'],true),'Mixed foreign count with old score');
 $bad=$make($now-5);$bad['play']['description']=['invalid'];try{v2_apply_play_catalog_batch([$package=>$bad],null,true);throw new RuntimeException('Malformed worker description accepted');}catch(InvalidArgumentException $expected){}
 // A second synthetic game exercises full-text discovery and refresh in this rollback.
 $pkg=$package.'.full';$full=$make($now-100);
 $full['metadata']['package_name']=$full['play']['package']=$pkg;
 $full['play']['description']="Play & win\n🎯 مرحبا";
 v2_apply_update_payload(['schema'=>1,'kind'=>'google_play','details_mode'=>'worker_patch','records'=>[$pkg=>$full]]);
 $find=$d->prepare('SELECT id FROM games WHERE package=?');$find->execute([$pkg]);$fid=(int)$find->fetchColumn();
 check(getRow($d,$fid)['description']===$full['play']['description'],'Full text missing on discovery');
 $full['play']['description']='Updated worker text';$full['play']['checked_at']=$now-90;
 v2_apply_play_catalog_batch([$pkg=>$full],null,true);
 check(getRow($d,$fid)['description']==='Updated worker text','Full text missing on refresh');
 $stale=$site;$stale['package']=$pkg;$stale['checked_at']=$now-95;
 v2_save_play($fid,$stale,null,true);
 check(getRow($d,$fid)['description']==='Updated worker text','Late site response replaced worker text');
 unset($full['play']['description']);
 foreach(['absent',null,''," \n "] as $i=>$text){
  $full['play']['checked_at']=$now-80+$i;
  if($i)$full['play']['description']=$text;
  v2_apply_play_catalog_batch([$pkg=>$full],null,true);
  check(getRow($d,$fid)['description']==='Updated worker text','Sparse patch erased worker text');
 }
 check((int)v2_detail($pkg)['play']['checked_at']===$now-90,'Sparse patch advanced description freshness');
 $stale['checked_at']=$now-10;$stale['description']='Newer website text';v2_save_play($fid,$stale,null,true);
 $full['play']['checked_at']=$now-20;$full['play']['description']='Late worker text';
 v2_apply_play_catalog_batch([$pkg=>$full],null,true);
 check(getRow($d,$fid)['description']==='Newer website text','Late worker replaced newer website text');
 $preferred=$make($now-3);$preferred['play']+=['release_source'=>'appstorespy','appstorespy_check'=>['state'=>'found','reason'=>'released','checked_at'=>$now-3]];$preferred['play']['release_ts']=1541030400;
 v2_apply_play_catalog_batch([$package=>$preferred],null,true);
 $g=getRow($d,$id);$detail=v2_detail($package);
 check((int)$g['release_ts']===1577836800&&$g['store_release_source']===null,'Existing release changed through worker envelope');
 $q=$d->prepare('SELECT state FROM play_appstorespy_checks WHERE game_id=?');$q->execute([$id]);check($q->fetchColumn()==='retry','Existing release evidence changed through worker envelope');
 $fallback=$make($now-1);v2_apply_play_catalog_batch([$package=>$fallback],null,true);
 check((int)getRow($d,$id)['release_ts']===1577836800,'Later worker changed frozen date');
 $d->prepare("UPDATE games SET store_release_ts=NULL,release_ts=NULL,release_basis='unknown' WHERE id=?")->execute([$id]);
 $missing=$make($now);v2_apply_play_catalog_batch([$package=>$missing],null,true);
 check(getRow($d,$id)['release_ts']===null&&getRow($d,$id)['store_release_ts']===null,'Existing missing date was rewritten by worker/history');
 $q=$d->prepare('SELECT COUNT(*) FROM install_samples WHERE game_id=?');$q->execute([$id]);check((int)$q->fetchColumn()===1,'Duplicate daily observations');

 // Existing identities survive a provider category change; discovery cannot create non-games.
 $changed=$make($now+1);$changed['categories']=[];$changed['existing_non_game_category']='TOOLS';$changed['play']['category']='Tools';$changed['play']['install_count']=321;
 v2_apply_play_catalog_batch([$package=>$changed],null,true);
 check((int)getRow($d,$id)['installs']===321,'Category change blocked current installs');
 $q=$d->prepare('SELECT total_installs FROM install_samples WHERE game_id=? AND observed_at=?');$q->execute([$id,$now+1]);check((int)$q->fetchColumn()===321,'Category change blocked history');
 check(getRow($d,$id)['category']==='game_puzzle','Non-game refresh erased catalog classification');
 $unknown=$package.'.unknown';$new=$changed;$new['metadata']['package_name']=$unknown;$new['play']['package']=$unknown;
 try{v2_apply_play_catalog_batch([$unknown=>$new],null,true);throw new RuntimeException('Non-game discovery allowed');}catch(InvalidArgumentException $expected){}
 // On-demand observations and recovery append exact timestamps, preserving every prior day.
 $observed=$site;$observed['checked_at']=$now+2;$observed['install_count']=350;
 v2_apply_play_observation($package,$observed);$q->execute([$id,$now+2]);check((int)$q->fetchColumn()===350,'On-demand history missing');
 $supplement=$partial;$supplement['play']['checked_at']=$now+3;$supplement['play']['install_count']=360;$supplement['install_storefront']='IN';$supplement['install_checked_at']=$now+4;$supplement['country_availability']=['schema'=>1,'package'=>$package,'version'=>$config['source_version'],'markets'=>['US'=>['state'=>'live','checked_at'=>$now+3],'IN'=>['state'=>'live','checked_at'=>$now+4]]];
 v2_apply_play_catalog_batch([$package=>$supplement],null,true);$q->execute([$id,$now+4]);check((int)$q->fetchColumn()===360,'Foreign supplemental install timestamp lost');
 $old=['package'=>$package,'revision'=>$now-86400,'points'=>[['observed_at'=>$now-86400,'total_installs'=>80,'period'=>1]]];
 $r=v2_history_append_observations([$old]);check($r['saved_observations']===1,'Older recovery was skipped');
 $r=v2_history_append_observations([$old]);check($r['saved_observations']===0&&$r['existing_observations']===1,'Recovery replay duplicated');
 $q->execute([$id,$now+4]);check((int)$q->fetchColumn()===360,'Recovery erased recent sample');
 $old['points'][0]['total_installs']=81;try{v2_history_append_observations([$old]);throw new RuntimeException('Conflict overwritten');}catch(DomainException $expected){}
 echo json_encode(['ok'=>true,'created'=>true,'description_preserved'=>true,'on_demand_description'=>true,'renames_and_media'=>true,'late_site_and_worker_protected'=>true,'replay'=>true,'missing_vs_empty'=>true,'removed_relisted'=>true,'daily_observation_unique'=>true,'writes_rolled_back'=>true]),PHP_EOL;
}finally{$d->rollBack();}
$q=$d->prepare('SELECT COUNT(*) FROM games WHERE package=?');$q->execute([$package]);check((int)$q->fetchColumn()===0,'Test game escaped rollback');
