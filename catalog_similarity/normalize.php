<?php
declare(strict_types=1);

// Stream related-export.php rows through the same normalizers as RelatedPool.
if (PHP_SAPI !== 'cli') exit(1);
ini_set('display_errors', 'stderr');
if (!in_array($argc,[2,3],true) || !is_dir($argv[1])) {
    fwrite(STDERR, "Usage: php normalize.php SERVER_ROOT < games.ndjson > games.bin\n");
    exit(1);
}
require_once $argv[1].'/catalog-migration/related-rank.php';
require_once $argv[1].'/public_html/chart/similar-games.php';

const STORE_IDS = ['mobile'=>0, 'windows'=>1, 'itch'=>2, 'microsoft'=>3, 'ios'=>4];
$profiles=isset($argv[2])?fopen($argv[2],'xb'):null;
$lineNumber = 0;
while (($line = fgets(STDIN)) !== false) {
    ++$lineNumber;
    $row = json_decode($line, false, 8, JSON_THROW_ON_ERROR);
    if (!is_array($row) || count($row) !== 7 || !is_int($row[0]) || $row[0] < 1 || $row[0] > 0xffffffff
        || !is_string($row[1]) || !isset(STORE_IDS[$row[1]]) || !is_string($row[2]) || !is_string($row[5])
        || ($row[1]==='ios' && (!is_string($row[6]) || !preg_match('/^ios:[1-9][0-9]{0,18}$/D',$row[6])))
        || ($row[1]==='itch' && (!is_string($row[6]) || !preg_match('/^itch:[1-9][0-9]*$/D',$row[6])))
        || ($row[1]==='microsoft' && (!is_string($row[6]) || !preg_match('/^ms:[a-z0-9]{12,14}$/D',$row[6])))) {
        throw new UnexpectedValueException("Invalid game at line $lineNumber");
    }
    [$id, $platform, $title, $developer, $availability, $description, $package] = $row;
    $words = similar_words($title);
    [$meaningful, $base] = related_title_parts($words);
    $terms = related_text($description);
    $guide = related_guide($title, $description);

    if($profiles){
        $lineOut=json_encode([$id,$platform,$title,$developer,$availability,$package,$words,$terms,$guide],
            JSON_UNESCAPED_SLASHES|JSON_UNESCAPED_UNICODE|JSON_THROW_ON_ERROR)."\n";
        if(fwrite($profiles,$lineOut)!==strlen($lineOut))throw new RuntimeException('Profile write failed');
    }
    $bytes = pack('V*', $id, STORE_IDS[$platform], $guide ? 1 : 0,
        count($words), count($meaningful), count($base), count($terms));
    foreach ([$words, array_keys($meaningful), $base, $terms] as $list) {
        foreach ($list as $token) {
            // PHP converts numeric keys such as "2048" to integers.
            $token = (string)$token;
            $bytes .= pack('V', strlen($token)).$token;
        }
    }
    $offset = 0;
    while ($offset < strlen($bytes)) {
        $written = fwrite(STDOUT, $offset ? substr($bytes, $offset) : $bytes);
        if (!$written) throw new RuntimeException("Write failed at line $lineNumber");
        $offset += $written;
    }
}
if($profiles&&!fclose($profiles))throw new RuntimeException('Profile close failed');
if (!feof(STDIN) || !fflush(STDOUT)) throw new RuntimeException('Incomplete normalization stream');
