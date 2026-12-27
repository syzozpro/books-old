<?php
declare(strict_types=1);
require_once __DIR__.'/bootstrap.php';
require_once __DIR__.'/transactions.php';
function v2_steam_detail(int $gameId):?array{
 return v2_atomic(catalog_v2_db(),fn()=>v2_steam_detail_snapshot($gameId));
}
function v2_steam_detail_snapshot(int $gameId):?array{
 $db=catalog_v2_db();
 $q=$db->prepare("SELECT s.*,g.package,c.is_free FROM store_details s JOIN games g ON g.id=s.game_id LEFT JOIN game_commerce c ON c.game_id=g.id WHERE s.game_id=? AND s.source='steam'");
 $q->execute([$gameId]);$r=$q->fetch();if(!$r)return null;
 $out=['appid'=>(int)substr($r['package'],6),'is_free'=>$r['is_free']===null?null:(bool)$r['is_free'],'release_label'=>$r['release_label'],'checked_at'=>$r['checked_at'],'achievements'=>$r['achievements'],'genres'=>[],'publishers'=>[],'categories'=>[],'screenshots'=>[],'trailers'=>[]];
 if(isset($r['has_demo']))$out['has_demo']=(bool)$r['has_demo'];
 $q=$db->prepare("SELECT kind,url,properties FROM game_media WHERE game_id=? AND source='steam' ORDER BY kind,position");$q->execute([$gameId]);
 foreach($q as $m){if($m['kind']==='screenshot')$out['screenshots'][]=$m['url'];elseif($m['kind']==='trailer')$out['trailers'][]=json_decode($m['properties'],true,64,JSON_THROW_ON_ERROR);}
 $q=$db->prepare("SELECT r.kind,f.label FROM store_detail_facets r JOIN facets f ON f.id=r.facet_id WHERE r.game_id=? AND r.source='steam' ORDER BY r.kind,r.position");$q->execute([$gameId]);$names=['genre'=>'genres','publisher'=>'publishers','store_category'=>'categories'];foreach($q as $f)$out[$names[$f['kind']]][]=$f['label'];
 $out['screenshots']=array_values(array_unique($out['screenshots'],SORT_STRING));return $out;
}
