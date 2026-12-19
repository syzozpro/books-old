<?php
declare(strict_types=1);
// Consume one or more complete candidate records, using the exported PHP
// matcher and its vocabulary. Nothing from the input is logged.
if(PHP_SAPI!=='cli'||$argc!==4)exit(1);
ini_set('display_errors','stderr');
require $argv[1].'/catalog-migration/related-rank.php';
require $argv[1].'/public_html/chart/similar-games.php';
$weights=json_decode(file_get_contents($argv[1].'/catalog-migration/related-frequency.json'),true,512,JSON_THROW_ON_ERROR);
if(empty($weights['mobile'])||empty($weights['windows']))throw new RuntimeException('Missing frequency dictionary');

function readBytes($stream,int $length,bool $end=false):?string {
    $bytes='';
    while(strlen($bytes)<$length){
        $s=fread($stream,$length-strlen($bytes));
        if($s===false||$s===''){
            if($end&&$bytes===''&&feof($stream))return null;
            throw new RuntimeException('Short input');
        }
        $bytes.=$s;
    }
    return $bytes;
}
function profile(int $id):array {
    global $offsets,$file;
    // Direct-mapped, bounded per-process cache. Eviction affects only I/O.
    static $cache=[];
    $slot=$id&65535;
    if(($cache[$slot][0]['id']??null)===$id)return $cache[$slot];
    if($id<1||($id+1)*12>strlen($offsets))throw new RuntimeException('Invalid profile ID');
    $r=unpack('Pstart/Vlength',$offsets,12*$id);
    if(!$r['length']||fseek($file,$r['start'])!==0)throw new RuntimeException('Missing profile');
    [$key,$platform,$title,$developer,$availability,$package,$words,$terms,$guide]=
        json_decode(readBytes($file,$r['length']),true,10,JSON_THROW_ON_ERROR);
    if($key!==$id)throw new RuntimeException('Wrong profile');
    return $cache[$slot]=[compact('id','platform','title','developer','availability','package'),$words,$terms,(bool)$guide];
}

$file=fopen($argv[2],'rb');
$offsets=file_get_contents($argv[3]);
if(!$file||!$offsets||strlen($offsets)%12)throw new RuntimeException('Invalid profile archive');
$last=$pairs=$accepted=$n=0;
while(($header=readBytes(STDIN,8,true))!==null){
    $r=unpack('Vid/Vcount',$header);
    $id=$r['id'];
    if($id<=$last||$r['count']*12>=strlen($offsets))throw new RuntimeException('Invalid source');
    $last=$id;
    [$row,$name,$terms]=profile($id);
    $ranker=count($terms)<DESC_MIN_SHARED
        ?new RelatedRank($name,[],[],$row['developer'])
        :new RelatedRank($name,$terms,$weights,$row['developer'],10.0);
    $prior=0;
    if($r['count']){
        foreach(unpack('V*',readBytes(STDIN,4*$r['count'])) as $other){
            if($other===$id||$other<=$prior)throw new RuntimeException('Invalid candidate');
            $prior=$other;
            [$game,$words,$text,$guide]=profile($other);
            $ranker->consider($game,$words,related_title($name,$words),'',$text,$guide);
        }
    }
    $hits=$ranker->finish();
    $out=pack('VV',$id,count($hits));
    foreach($hits as $hit)$out.=pack('Ve',$hit['id'],$hit['similarity']['score']);
    for($pos=0;$pos<strlen($out);$pos+=$written){
        $written=fwrite(STDOUT,$pos?substr($out,$pos):$out);
        if(!$written)throw new RuntimeException('Short output');
    }
    $pairs+=$r['count'];
    $accepted+=count($hits);
    unset($ranker,$hits);
    if(++$n%2000===0)fwrite(STDERR,"Ranked $n sources, $pairs pairs, $accepted final matches\n");
}
if(!fflush(STDOUT))throw new RuntimeException('Incomplete output');
fwrite(STDERR,"Finished $n sources, $pairs pairs, $accepted final matches\n");
