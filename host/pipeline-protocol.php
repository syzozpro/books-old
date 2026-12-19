<?php
declare(strict_types=1);require_once __DIR__.'/pipeline-submit.php';require_once __DIR__.'/pipeline-cycle.php';require_once __DIR__.'/pipeline-discovery.php';require_once __DIR__.'/pipeline-rankings.php';require_once __DIR__.'/pipeline-runs.php';
/** Authenticated forced-command boundary: no controller operations exposed. */
function pipeline_request(array $request):array {
 if(($request['schema']??null)!==2||!is_int($request['cycle']??null)||$request['cycle']<1)throw new InvalidArgumentException('Invalid pipeline request');
 $provider=$request['provider']??null;if(!is_string($provider))throw new InvalidArgumentException('Missing provider');pipeline_provider($provider);
 $cycle=$request['cycle'];$action=$request['action']??null;
 if($provider==='google_play'&&in_array($action,['release-current','release-submit','appstorespy-submit'],true)){
  pipeline_require_active($cycle,$provider);
  if($action==='release-current')return ['games'=>[]];
  throw new DomainException('Existing release dates require the dedicated release workflow');
 }
 if(is_string($action)&&str_starts_with($action,'discovery-')){
  pipeline_require_active($cycle,$provider);
  if($action==='discovery-retry-current'&&is_int($request['slot']??null))return pipeline_discovery_retry_current($cycle,$request['slot'],$provider);
  if($provider==='steam'&&$action==='discovery-retry-submit'&&is_int($request['slot']??null)&&is_array($request['packages']??null)&&is_array($request['records']??null)&&is_array($request['details']??null)&&is_array($request['excluded']??null)&&is_int($request['checked_at']??null))return pipeline_steam_discovery_retry_submit($cycle,$request['slot'],$request['packages'],$request['records'],$request['details'],$request['excluded'],$request['checked_at']);
  if($provider==='google_play'&&$action==='discovery-retry-submit'&&is_int($request['slot']??null)&&is_array($request['packages']??null)&&is_array($request['records']??null)&&is_array($request['excluded']??null)&&is_array($request['deferred']??null))return pipeline_discovery_retry_submit($cycle,$request['slot'],$request['packages'],$request['records'],$request['excluded'],$request['deferred']);
  if($action==='discovery-current'){$q=catalog_v2_db()->prepare('SELECT manifest FROM pipeline_discovery_plans WHERE cycle_id=? AND provider=?');$q->execute([$cycle,$provider]);$m=$q->fetchColumn();return ['manifest'=>$m===false?null:json_decode($m,true,512,JSON_THROW_ON_ERROR)];}
  if($action==='discovery-pages-current'&&is_array($request['pages']??null))return pipeline_discovery_pages_current($cycle,$provider,$request['pages']);
  if($action==='discovery-page-current'&&is_int($request['page']??null)&&$request['page']>=0&&($provider==='google_play'||$request['page']<100000)){$q=catalog_v2_db()->prepare('SELECT packages,processed,total_items FROM pipeline_discovery_pages WHERE cycle_id=? AND provider=? AND page_number=?');$q->execute([$cycle,$provider,$request['page']]);$r=$q->fetch();if(!$r||($provider==='steam'&&$r['packages']===null))return ['page'=>null];$page=['processed'=>(int)$r['processed'],'total'=>(int)$r['total_items']];if($r['packages']!==null)$page['packages']=json_decode($r['packages'],true,512,JSON_THROW_ON_ERROR);return ['page'=>$page];}
  if($action==='discovery-plan'&&is_array($request['manifest']??null))return pipeline_discovery_plan($cycle,$provider,$request['manifest']);
  if($action==='discovery-known'&&is_array($request['packages']??null))return ['packages'=>pipeline_discovery_known($request['packages'],$provider)];
  if($action==='discovery-page'&&is_int($request['page']??null)&&is_string($request['content_hash']??null)&&is_int($request['total']??null))return pipeline_discovery_page($cycle,$provider,$request['page'],$request['content_hash'],$request['total'],$request['packages']??null);
  if($action==='discovery-submit'&&is_int($request['page']??null)&&is_int($request['offset']??null)&&is_array($request['packages']??null)&&is_array($request['records']??null)&&is_array($request['excluded']??null)){if($provider==='google_play')return pipeline_discovery_submit($cycle,$request['page'],$request['offset'],$request['packages'],$request['records'],$request['excluded'],$request['deferred']??[]);if(!is_array($request['details']??null)||!is_int($request['checked_at']??null))throw new InvalidArgumentException('Invalid Steam discovery payload');return pipeline_steam_discovery_submit($cycle,$request['page'],$request['offset'],$request['packages'],$request['records'],$request['details'],$request['excluded'],$request['checked_at']);}
  if($action==='discovery-finish')return pipeline_finish_discovery($cycle,$provider);
  throw new InvalidArgumentException('Invalid discovery operation');
 }
 if($action==='ranking-resolve'){if($provider!=='steam'||!is_array($request['packages']??null)||!is_array($request['records']??null)||!is_array($request['details']??null)||!is_array($request['excluded']??null)||!is_int($request['checked_at']??null))throw new InvalidArgumentException('Invalid ranking resolution');return pipeline_resolve_ranked_games($cycle,$request['packages'],$request['records'],$request['details'],$request['excluded'],$request['checked_at']);}
 if($action==='ranking-known'&&$provider==='steam'){return ['packages'=>pipeline_ranking_known($request['packages']??null)];}
 if($action==='ranking-status'){if($provider!=='steam')throw new InvalidArgumentException('Invalid ranking provider');$q=catalog_v2_db()->prepare('SELECT list FROM pipeline_ranking_receipts WHERE cycle_id=?');$q->execute([$cycle]);return ['lists'=>$q->fetchAll(PDO::FETCH_COLUMN)];}
 if($action==='ranking-publish'){if($provider!=='steam'||!is_array($request['snapshot']??null))throw new InvalidArgumentException('Invalid ranking request');return pipeline_publish_ranking($cycle,$request['snapshot']);}
 if($action==='claim'){
  $limit=$request['limit']??50;if(!is_int($limit)||$limit<1||$limit>50)throw new InvalidArgumentException('Invalid batch size');return pipeline_claim($cycle,$provider,$limit);
 }
 if($action==='status')return pipeline_stage_status($cycle,$provider);
 if($action==='submit'){
  if(!is_int($request['batch']??null)||$request['batch']<1||!is_string($request['lease_token']??null)||!is_array($request['records']??null))throw new InvalidArgumentException('Invalid submission');
  $result=$provider==='google_play'?pipeline_submit_play($cycle,$request['batch'],$request['lease_token'],$request['records'],$request['deferred']??[]):pipeline_submit_steam($cycle,$request['batch'],$request['lease_token'],['records'=>$request['records'],'details'=>$request['details']??null,'checked_at'=>$request['checked_at']??null,'deferred'=>$request['deferred']??[]]);return ['state'=>'committed','cycle'=>$cycle,'batch'=>$request['batch'],'result'=>$result];
 }
 throw new InvalidArgumentException('Unsupported pipeline action');
}
