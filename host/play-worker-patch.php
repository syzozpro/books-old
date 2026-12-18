<?php
declare(strict_types=1);
require_once __DIR__.'/mobile-write.php';
require_once __DIR__.'/play-contacts.php';
require_once __DIR__.'/appstorespy-checks.php';
/** Both older sparse workers and workers with full Play text are supported. */
function v2_validate_play_worker_patch(array $a,string $package):void {
 if(($a['package']??null)!==$package||!is_int($a['checked_at']??null)||$a['checked_at']<1||$a['checked_at']>time()+300)throw new InvalidArgumentException('Invalid worker Play observation');
 if(isset($a['description'])&&(!is_string($a['description'])||strlen($a['description'])>32768||str_contains($a['description'],"\0")||!preg_match('//u',$a['description'])))throw new InvalidArgumentException('Invalid Play description');
 $allowed=['package','checked_at','source','description','install_count','install_floor','install_display','rating','rating_count','release_ts','release_source','release_fallback_ts','release_date','category','publisher_url','screenshots','video','header_image','contacts','appstorespy_check'];
 if(array_diff(array_keys($a),$allowed))throw new InvalidArgumentException('Unknown worker Play field');
 if(isset($a['appstorespy_check'])){
  if(!is_array($a['appstorespy_check'])||isset($a['appstorespy_check']['release']))throw new InvalidArgumentException('Invalid worker preferred-source check');
  spy_validate_check($a['appstorespy_check']);
  if($a['appstorespy_check']['state']==='found'&&(($a['release_source']??null)!=='appstorespy'||!isset($a['release_ts'])))throw new InvalidArgumentException('Preferred-source date missing');
 }
 if(isset($a['release_source'])&&(!in_array($a['release_source'],['appstorespy','google_play'],true)||!isset($a['release_ts'])))throw new InvalidArgumentException('Invalid release source');
 if(array_key_exists('contacts',$a)){if(!is_array($a['contacts']))throw new InvalidArgumentException('Invalid worker contacts');v2_validate_play_contacts($a['contacts']);}
 if(isset($a['release_fallback_ts'])&&(!is_int($a['release_fallback_ts'])||$a['release_fallback_ts']<1||$a['release_fallback_ts']>time()+300||isset($a['release_ts'])))throw new InvalidArgumentException('Invalid update-date fallback');
 foreach(['source','install_display','release_date','category','publisher_url','video','header_image'] as $field)if(array_key_exists($field,$a)&&$a[$field]!==null&&(!is_string($a[$field])||!preg_match('//u',$a[$field])||strlen($a[$field])>8192))throw new InvalidArgumentException('Invalid '.$field);
 foreach(['publisher_url','video','header_image'] as $field)if(isset($a[$field])&&(!filter_var($a[$field],FILTER_VALIDATE_URL)||parse_url($a[$field],PHP_URL_SCHEME)!=='https'))throw new InvalidArgumentException('Invalid media URL');
 if(array_key_exists('screenshots',$a)){
  if(!is_array($a['screenshots'])||!array_is_list($a['screenshots'])||count($a['screenshots'])>256)throw new InvalidArgumentException('Invalid screenshot collection');
  foreach($a['screenshots'] as $url)if(!is_string($url)||strlen($url)>8192||!filter_var($url,FILTER_VALIDATE_URL)||parse_url($url,PHP_URL_SCHEME)!=='https')throw new InvalidArgumentException('Invalid screenshot URL');
 }
}
function v2_save_play_worker_patch(int $id,array $a,bool $catalogApplied):int {
 $d=catalog_v2_db();
 if(!$d->inTransaction())throw new LogicException('Worker patch requires parent transaction');
 $contactsSaved=array_key_exists('contacts',$a)?(int)v2_save_play_contacts($d,$id,$a['contacts'],(int)$a['checked_at']):0;
 if(!$catalogApplied)return $contactsSaved;
 $q=$d->prepare("SELECT checked_at FROM store_details WHERE game_id=? AND source='play'");$q->execute([$id]);$siteClock=$q->fetchColumn();
 if($siteClock!==false&&(int)$siteClock>=(int)$a['checked_at'])return $contactsSaved;
 // Only a full description advances the Play detail clock. Sparse updates
 // still allow on-demand fetching and cannot erase a previous observation.
 $d->prepare("INSERT IGNORE INTO store_details(game_id,source,checked_at) VALUES(?,'play',NULL)")->execute([$id]);
 $description=$a['description']??'';
 if(preg_match('/\S/u',$description)){
  $d->prepare("UPDATE game_details g JOIN store_details s ON s.game_id=g.game_id AND s.source='play'
               SET g.description=?,s.checked_at=? WHERE g.game_id=?")->execute([$description,$a['checked_at'],$id]);
 }
 $d->prepare('INSERT IGNORE INTO play_details(game_id,listing_only) VALUES(?,1)')->execute([$id]);
 $patch=array_intersect_key($a,array_flip(['publisher_url','install_display','category','source']));
 if($patch){$set=implode(',',array_map(fn($key)=>'`'.$key.'`=?',array_keys($patch)));$d->prepare('UPDATE play_details SET '.$set.' WHERE game_id=?')->execute([...array_values($patch),$id]);}
 foreach(['screenshots'=>'screenshot','video'=>'video'] as $field=>$kind){
  if(!array_key_exists($field,$a))continue;
  $d->prepare("DELETE FROM game_media WHERE game_id=? AND source='play' AND kind=?")->execute([$id,$kind]);
  $urls=$field==='screenshots'?array_values(array_unique($a[$field])):($a[$field]===null?[]:[$a[$field]]);
  $rows=[];foreach($urls as $position=>$url)$rows[]=[$id,'play',$kind,$position,$url,null];
  v2_upsert_rows($d,'game_media',['game_id','source','kind','position','url','properties'],$rows);
 }
 return 1;
}
