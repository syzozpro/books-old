<?php
declare(strict_types=1);
require_once __DIR__.'/steam-metrics-update.php';
require_once __DIR__.'/mobile-write.php';require_once __DIR__.'/steam-facets.php';
/** Persist Steam listing fields once; review metrics belong to the metric writer. */
function v2_save_steam_detail(array $record):bool {
 steam_detail_documents([$record],[['appid'=>$record['appid']??null]]);
 if(array_key_exists('has_demo',$record)&&!is_bool($record['has_demo']))throw new InvalidArgumentException('Invalid Steam demo flag');
 foreach(['description'=>2000000,'short_description'=>2000000,'release_label'=>255] as $key=>$limit)if(isset($record[$key])&&(!is_string($record[$key])||!preg_match('//u',$record[$key])||mb_strlen($record[$key])>$limit))throw new InvalidArgumentException('Invalid '.$key);
 if(isset($record['achievements'])&&(!is_int($record['achievements'])||$record['achievements']<0||$record['achievements']>4294967295))throw new InvalidArgumentException('Invalid achievements');
 foreach(['screenshots','trailers','genres','publishers','categories'] as $key){if(!array_key_exists($key,$record))continue;if(!is_array($record[$key])||!array_is_list($record[$key])||count($record[$key])>1000)throw new InvalidArgumentException('Invalid '.$key);}
 foreach($record['screenshots']??[] as $url)if(!is_string($url)||strlen($url)>8192||!filter_var($url,FILTER_VALIDATE_URL)||!in_array(parse_url($url,PHP_URL_SCHEME),['https','http'],true))throw new InvalidArgumentException('Invalid screenshot');
 foreach($record['trailers']??[] as $trailer)if(!is_array($trailer)||array_is_list($trailer))throw new InvalidArgumentException('Invalid trailer');
 v2_normalize_steam_facets($record);
 foreach(['header_image','card_image'] as $key)if(array_key_exists($key,$record)&&$record[$key]!==null&&(!is_string($record[$key])||strlen($record[$key])>8192||!filter_var($record[$key],FILTER_VALIDATE_URL)||!in_array(parse_url($record[$key],PHP_URL_SCHEME),['https','http'],true)))throw new InvalidArgumentException('Invalid artwork');
 $db=catalog_v2_db();return v2_atomic($db,function()use($db,$record){
  $q=$db->prepare("SELECT id,catalog_checked_at FROM games WHERE package=? AND platform='windows' FOR UPDATE");$q->execute(['steam:'.$record['appid']]);$game=$q->fetch();if(!$game)throw new InvalidArgumentException('Discover the Steam game first');$id=(int)$game['id'];
  $q=$db->prepare("SELECT checked_at FROM store_details WHERE game_id=? AND source='steam'");$q->execute([$id]);$at=$q->fetchColumn();if($at!==false&&(int)$at>=$record['checked_at'])return false;
  $cols=['game_id','source','checked_at'];$values=[$id,'steam',$record['checked_at']];foreach(['release_label','achievements'] as $key)if(array_key_exists($key,$record)){$cols[]=$key;$values[]=$record[$key];}
  if(array_key_exists('has_demo',$record)){$cols[]='has_demo';$values[]=(int)$record['has_demo'];}
  v2_upsert_rows($db,'store_details',$cols,[$values]);
  foreach(['header_image'=>'artwork_fallback','card_image'=>'card_image'] as $key=>$column)if(array_key_exists($key,$record)&&(int)$record['checked_at']>=(int)($game['catalog_checked_at']??0))$db->prepare("UPDATE game_details SET $column=? WHERE game_id=?")->execute([$record[$key],$id]);
  $description=$record['description']??null;if(is_string($description))$db->prepare('UPDATE game_details SET description=? WHERE game_id=?')->execute([$description,$id]);
  // Short text only fills an absent full description; never a second stored description.
  elseif(!empty($record['short_description']))$db->prepare("UPDATE game_details SET description=? WHERE game_id=? AND (description IS NULL OR description='')")->execute([$record['short_description'],$id]);
  foreach(['screenshots'=>'screenshot','trailers'=>'trailer'] as $key=>$kind){if(!array_key_exists($key,$record))continue;$db->prepare("DELETE FROM game_media WHERE game_id=? AND source='steam' AND kind=?")->execute([$id,$kind]);$rows=[];$values=$kind==='screenshot'?array_values(array_unique($record[$key])):$record[$key];foreach($values as $i=>$value)$rows[]=[$id,'steam',$kind,$i,$kind==='screenshot'?$value:null,$kind==='trailer'?json_encode($value,JSON_THROW_ON_ERROR|JSON_UNESCAPED_SLASHES|JSON_UNESCAPED_UNICODE):null];v2_upsert_rows($db,'game_media',['game_id','source','kind','position','url','properties'],$rows);}
  foreach(['genres'=>'genre','publishers'=>'publisher','categories'=>'store_category'] as $key=>$kind){if(!array_key_exists($key,$record))continue;$db->prepare("DELETE FROM store_detail_facets WHERE game_id=? AND source='steam' AND kind=?")->execute([$id,$kind]);$labels=array_values(array_unique($record[$key]));$rows=[];$seen=[];$facets=v2_resolve_facet_ids($db,$kind,$labels);foreach($labels as $label){$facet=$facets[$label];if(isset($seen[$facet]))continue;$seen[$facet]=true;$rows[]=[$id,'steam',$kind,count($rows),$facet];}v2_upsert_rows($db,'store_detail_facets',['game_id','source','kind','position','facet_id'],$rows);}
  return true;
 });
}
