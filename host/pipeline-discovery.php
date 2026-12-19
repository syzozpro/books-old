<?php
declare(strict_types=1);require_once __DIR__.'/pipeline-submit.php';require_once __DIR__.'/pipeline-discovery-issues.php';
function pipeline_require_active(int $cycle,string $provider):void {
 pipeline_provider($provider);$q=catalog_v2_db()->prepare('SELECT c.state,x.paused FROM pipeline_control x JOIN pipeline_cycles c ON c.id=x.active_cycle WHERE x.id=1 AND c.id=?');$q->execute([$cycle]);$r=$q->fetch();
 if(!$r||(int)$r['paused']||$r['state']!==($provider==='google_play'?'play':'steam'))throw new RuntimeException('Provider stage is not active');
}
function pipeline_discovery_plan(int $cycle,string $provider,array $manifest):array {
 pipeline_provider($provider);
 if($provider==='google_play'){
  if(!is_string($manifest['snapshot']??null)||!preg_match('/^\d{4}-\d{2}-\d{2}_\d{8,12}$/D',$manifest['snapshot'])||!is_int($manifest['pages']??null)||$manifest['pages']<1)throw new InvalidArgumentException('Invalid discovery manifest');
  $manifest=['snapshot'=>$manifest['snapshot'],'pages'=>$manifest['pages']];
 }else{
  if(!is_int($manifest['total']??null)||$manifest['total']<1||$manifest['total']>10000000||($manifest['page_size']??null)!==100)throw new InvalidArgumentException('Invalid Steam discovery manifest');
  $manifest=['total'=>$manifest['total'],'page_size'=>100,'pages'=>(int)ceil($manifest['total']/100)];
 }
 $wire=json_encode($manifest,JSON_THROW_ON_ERROR);$hash=hash('sha256',$wire);$d=catalog_v2_db();
 return v2_atomic($d,function()use($d,$cycle,$provider,$manifest,$wire,$hash){
  $d->query('SELECT id FROM pipeline_control WHERE id=1 FOR UPDATE')->fetchColumn();pipeline_require_active($cycle,$provider);
  $q=$d->prepare('SELECT manifest_hash FROM pipeline_discovery_plans WHERE cycle_id=? AND provider=?');$q->execute([$cycle,$provider]);$existing=$q->fetchColumn();
  if($existing!==false){if(!hash_equals($existing,$hash))throw new InvalidArgumentException('Discovery snapshot changed within cycle');return $manifest;}
  $d->prepare('INSERT INTO pipeline_discovery_plans(cycle_id,provider,manifest,manifest_hash,page_count) VALUES(?,?,?,?,?)')->execute([$cycle,$provider,$wire,$hash,$manifest['pages']]);return $manifest;
 });
}
/** Bounded primary-key lookups; completed receipts are immutable within a cycle. */
function pipeline_discovery_pages_current(int $cycle,string $provider,array $pages):array {
 pipeline_provider($provider);if(!array_is_list($pages)||!$pages||count($pages)>50||count(array_unique($pages,SORT_REGULAR))!==count($pages))throw new InvalidArgumentException('Invalid discovery page batch');
 foreach($pages as $page)if(!is_int($page)||$page<0||($provider==='steam'&&$page>=100000))throw new InvalidArgumentException('Invalid discovery page number');
 $marks=implode(',',array_fill(0,count($pages),'?'));$q=catalog_v2_db()->prepare('SELECT page_number,processed,total_items FROM pipeline_discovery_pages WHERE cycle_id=? AND provider=? AND page_number IN ('.$marks.') ORDER BY page_number');$q->execute(array_merge([$cycle,$provider],$pages));$out=[];
 foreach($q as $r)$out[]=['page'=>(int)$r['page_number'],'processed'=>(int)$r['processed'],'total'=>(int)$r['total_items']];return ['pages'=>$out];
}
function pipeline_discovery_page(int $cycle,string $provider,int $page,string $hash,int $total,?array $packages=null):array {
 if(!preg_match('/^[a-f0-9]{64}$/D',$hash)||$total<0||$total>100000)throw new InvalidArgumentException('Invalid discovery page');$d=catalog_v2_db();
 if($provider==='steam'||$packages!==null){$max=$provider==='steam'?100:1000;if($packages===null||!array_is_list($packages)||count($packages)>$max||count($packages)!==$total)throw new InvalidArgumentException('Invalid discovery page identities');foreach($packages as $p)if(!is_string($p)||strlen($p)>250||!preg_match($provider==='steam'?'/^steam:[1-9][0-9]{0,9}$/D':'/^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+$/D',$p))throw new InvalidArgumentException('Invalid discovery page identity');if(count(array_unique($packages))!==$total)throw new InvalidArgumentException('Duplicate discovery page identity');$ordered=$packages;sort($ordered,SORT_STRING);if($ordered!==$packages||hash('sha256',implode("\n",$packages))!==$hash)throw new InvalidArgumentException('Invalid discovery page identity hash');}
 return v2_atomic($d,function()use($d,$cycle,$provider,$page,$hash,$total,$packages){
  pipeline_require_active($cycle,$provider);$q=$d->prepare('SELECT page_count FROM pipeline_discovery_plans WHERE cycle_id=? AND provider=?');$q->execute([$cycle,$provider]);$count=$q->fetchColumn();if($count===false||$page<0||$page>=(int)$count)throw new InvalidArgumentException('Unplanned discovery page');
  $d->prepare('INSERT IGNORE INTO pipeline_discovery_pages(cycle_id,provider,page_number,content_hash,total_items,packages) VALUES(?,?,?,?,?,?)')->execute([$cycle,$provider,$page,$hash,$total,$provider==='steam'?json_encode($packages,JSON_THROW_ON_ERROR):null]);
  $q=$d->prepare('SELECT content_hash,total_items,processed,packages FROM pipeline_discovery_pages WHERE cycle_id=? AND provider=? AND page_number=? FOR UPDATE');$q->execute([$cycle,$provider,$page]);$r=$q->fetch();
  if($provider==='steam'&&$r['packages']!==null)return ['processed'=>(int)$r['processed'],'total'=>(int)$r['total_items'],'packages'=>json_decode($r['packages'],true,512,JSON_THROW_ON_ERROR)];
  if(!hash_equals($r['content_hash'],$hash)||(int)$r['total_items']!==$total)throw new InvalidArgumentException('Discovery page changed; refuse mixed snapshots');$out=['processed'=>(int)$r['processed'],'total'=>(int)$r['total_items']];if($provider==='google_play'&&$packages!==null){$chunk=array_slice($packages,$out['processed'],50);$out['known_offset']=$out['processed'];$out['known']=$chunk?pipeline_discovery_known($chunk,$provider):[];}return $out;
 });
}
function pipeline_discovery_known(array $packages,string $provider='google_play'):array {
 $platform=pipeline_provider($provider);
 if(!$packages||!array_is_list($packages)||count($packages)>50||count(array_unique($packages))!==count($packages))throw new InvalidArgumentException('Invalid discovery identities');
 foreach($packages as $p)if(!is_string($p)||strlen($p)>250||!preg_match($provider==='google_play'?'/^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+$/D':'/^steam:[1-9][0-9]{0,9}$/D',$p))throw new InvalidArgumentException('Invalid package');
 $marks=implode(',',array_fill(0,count($packages),'?'));$q=catalog_v2_db()->prepare("SELECT package FROM games WHERE platform=? AND package IN ($marks)");$q->execute(array_merge([$platform],$packages));return $q->fetchAll(PDO::FETCH_COLUMN);
}
function pipeline_discovery_submit(int $cycle,int $page,int $offset,array $packages,array $records,array $excluded,array $deferred=[]):array {
 pipeline_validate_discovery_deferred($deferred);
 $known=pipeline_discovery_known($packages);$ordered=$packages;sort($ordered,SORT_STRING);if($ordered!==$packages||$offset<0)throw new InvalidArgumentException('Discovery chunks must be sorted');
 if(array_intersect(array_keys($deferred),array_merge(array_keys($records),array_keys($excluded))))throw new InvalidArgumentException('Overlapping discovery outcomes');
 $all=array_merge(array_keys($records),array_keys($excluded),array_keys($deferred),$known);$all=array_values(array_unique($all));sort($all,SORT_STRING);if($all!==$packages||array_intersect(array_keys($records),array_keys($excluded)))throw new InvalidArgumentException('Incomplete discovery outcomes');
 foreach($excluded as $p=>$e)if(!is_array($e)||!in_array($e['evidence']??null,['play_rpc_not_found','play_non_game_category'],true))throw new InvalidArgumentException('Unverified discovery exclusion');
 $payload=[$records,$excluded];if($deferred)$payload[]=$deferred;
 return pipeline_commit_discovery_page($cycle,'google_play',$page,$offset,$packages,$payload,function()use($cycle,$records,$excluded,$deferred,$known){
  $result=$records?v2_apply_update_envelope(['schema'=>1,'kind'=>'google_play','details_mode'=>'worker_patch','records'=>$records]):[];
  pipeline_save_discovery_outcomes(catalog_v2_db(),$cycle,array_values(array_diff(array_unique(array_merge($known,array_keys($records),array_keys($excluded))),array_keys($deferred))),$deferred);
  return $deferred?$result+['deferred_discovery_observations'=>count($deferred)]:$result;
 });
}
function pipeline_commit_discovery_page(int $cycle,string $provider,int $page,int $offset,array $packages,array $payload,Closure $apply):array {
 $hash=hash('sha256',json_encode([$packages,$payload],JSON_THROW_ON_ERROR|JSON_UNESCAPED_SLASHES));$d=catalog_v2_db();
 return v2_atomic($d,function()use($d,$cycle,$provider,$page,$offset,$packages,$hash,$apply){
  pipeline_require_active($cycle,$provider);$q=$d->prepare('SELECT * FROM pipeline_discovery_pages WHERE cycle_id=? AND provider=? AND page_number=? FOR UPDATE');$q->execute([$cycle,$provider,$page]);$saved=$q->fetch();if(!$saved)throw new InvalidArgumentException('Unregistered discovery page');
  if($saved['last_offset']!==null&&(int)$saved['last_offset']===$offset){if(!hash_equals($saved['last_hash'],$hash))throw new InvalidArgumentException('Conflicting discovery replay');return json_decode($saved['last_receipt'],true,512,JSON_THROW_ON_ERROR);}
  if($provider==='steam'&&$saved['packages']!==null&&array_slice(json_decode($saved['packages'],true,512,JSON_THROW_ON_ERROR),$offset,count($packages))!==$packages)throw new InvalidArgumentException('Steam chunk does not match saved page');
  if((int)$saved['processed']!==$offset||$offset+count($packages)>(int)$saved['total_items']||!$packages||strcmp($packages[0],$saved['last_package'])<=0)throw new InvalidArgumentException('Out-of-order discovery chunk');
  $out=$apply();$receipt=['processed'=>$offset+count($packages),'result'=>$out];$d->prepare('UPDATE pipeline_discovery_pages SET processed=?,last_package=?,last_offset=?,last_hash=?,last_receipt=? WHERE cycle_id=? AND provider=? AND page_number=?')->execute([$receipt['processed'],end($packages),$offset,$hash,json_encode($receipt,JSON_THROW_ON_ERROR),$cycle,$provider,$page]);return $receipt;
 });
}
function pipeline_valid_steam_exclusion(string $package,mixed $r):bool {
 if(!is_array($r)||!preg_match('/^steam:[1-9][0-9]{0,9}$/D',$package)||($r['appid']??null)!==(int)substr($package,6))return false;
 if(($r['evidence']??null)==='steam_listing_unavailable')return is_int($r['success']??null)&&$r['success']>=0&&$r['success']<=10000&&$r['success']!==1;
 if(($r['evidence']??null)==='steam_identity_alias')return ($r['success']??null)===1&&pipeline_valid_steam_alias($r['appid'],$r['canonical_appid']??null,$r['store_url_path']??null);
 if(($r['evidence']??null)==='steam_title_unavailable')return ($r['success']??null)===1&&($r['title']??null)==='';
 if(($r['evidence']??null)==='steam_platform_unavailable')return ($r['success']??null)===1&&array_key_exists('windows',$r)&&$r['windows']===null;
 return ($r['evidence']??null)==='steam_store_ineligible'&&($r['success']??null)===1&&((is_int($r['type']??null)&&$r['type']!==0)||($r['windows']??null)===false);
}
function pipeline_validate_steam_outcomes(array $packages,array $records,array $details,array $excluded,int $at):void {
 if($at<1||$at>time()+300)throw new InvalidArgumentException("Invalid observation time");
 $known=pipeline_discovery_known($packages,'steam');$ordered=$packages;sort($ordered,SORT_STRING);if($ordered!==$packages||!array_is_list($records)||!array_is_list($details))throw new InvalidArgumentException('Invalid Steam discovery chunk');
 $rowIds=[];foreach($records as $r){if(!is_array($r)||!is_int($r['appid']??null))throw new InvalidArgumentException('Invalid Steam discovery record');$rowIds[]='steam:'.$r['appid'];}
 $detailIds=[];foreach($details as $r){if(!is_array($r)||!is_int($r['appid']??null)||($r['checked_at']??null)!==$at)throw new InvalidArgumentException('Invalid Steam discovery details');$detailIds[]='steam:'.$r['appid'];}sort($detailIds,SORT_STRING);sort($rowIds,SORT_STRING);if($detailIds!==$rowIds||count(array_unique($rowIds))!==count($rowIds))throw new InvalidArgumentException('Incomplete Steam discovery details');
 foreach($excluded as $p=>$r)if(!pipeline_valid_steam_exclusion($p,$r))throw new InvalidArgumentException('Invalid Steam exclusion');
 $all=array_values(array_unique(array_merge($known,$rowIds,array_keys($excluded))));sort($all,SORT_STRING);if($all!==$packages||array_intersect($rowIds,array_keys($excluded)))throw new InvalidArgumentException('Incomplete Steam discovery outcomes');
}
function pipeline_steam_discovery_submit(int $cycle,int $page,int $offset,array $packages,array $records,array $details,array $excluded,int $at):array {
 if($offset<0)throw new InvalidArgumentException("Invalid offset");
 pipeline_validate_steam_outcomes($packages,$records,$details,$excluded,$at);
 return pipeline_commit_discovery_page($cycle,'steam',$page,$offset,$packages,[$records,$details,$excluded,$at],fn()=>pipeline_apply_steam_discovery_outcomes($cycle,$packages,$records,$details,$excluded,$at));
}

function pipeline_finish_discovery(int $cycle,string $provider):array {
 $d=catalog_v2_db();return v2_atomic($d,function()use($d,$cycle,$provider){
  $d->query('SELECT id FROM pipeline_control WHERE id=1 FOR UPDATE')->fetchColumn();pipeline_require_active($cycle,$provider);
  $q=$d->prepare('SELECT page_count FROM pipeline_discovery_plans WHERE cycle_id=? AND provider=?');$q->execute([$cycle,$provider]);$count=$q->fetchColumn();if($count===false)throw new RuntimeException('Discovery not planned');
  $q=$d->prepare('SELECT COUNT(*) FROM pipeline_discovery_pages WHERE cycle_id=? AND provider=? AND processed=total_items');$q->execute([$cycle,$provider]);$done=(int)$q->fetchColumn();if($done!==(int)$count)return ['state'=>'pending','completed_pages'=>$done,'pages'=>(int)$count];
  $d->prepare('UPDATE pipeline_stages SET discovery_done=1 WHERE cycle_id=? AND provider=?')->execute([$cycle,$provider]);return ['state'=>'done','completed_pages'=>$done];
 });
}
