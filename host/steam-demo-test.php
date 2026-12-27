<?php
declare(strict_types=1);
if (PHP_SAPI !== 'cli') exit;
require_once __DIR__.'/steam-detail-write.php';
require_once __DIR__.'/store-read.php';

// Shadow the live detail table for this connection only.
$db = catalog_v2_db();
$game = $db->query("SELECT id,package FROM games WHERE platform='windows' AND package LIKE 'steam:%' LIMIT 1")->fetch();
if (!$game) throw new RuntimeException('Missing Steam fixture');
$id = (int)$game['id'];
$record = ['schema'=>1, 'appid'=>(int)substr($game['package'], 6)];
$db->exec('CREATE TEMPORARY TABLE steam_demo_fixture LIKE store_details');
$db->exec('CREATE TEMPORARY TABLE store_details LIKE steam_demo_fixture');
$db->exec('DROP TEMPORARY TABLE steam_demo_fixture');
$db->beginTransaction();
try {
    $at = time() - 10;
    $check = static function(bool $ok): void {
        if (!$ok) throw new RuntimeException('Unexpected Steam demo result');
    };
    $save = static fn(int $time, array $fields) => v2_save_steam_detail($record + ['checked_at'=>$time] + $fields);
    $check($save($at, []));
    $check(!array_key_exists('has_demo', v2_steam_detail($id)));
    $check($save($at+1, ['has_demo'=>true]));
    $check(v2_steam_detail($id)['has_demo'] === true);
    $check($save($at+2, []));
    $check(!$save($at+1, ['has_demo'=>false]));
    $check(!$save($at+2, ['has_demo'=>false]));
    $check(v2_steam_detail($id)['has_demo'] === true);
    $check($save($at+3, ['has_demo'=>false]));
    $check(v2_steam_detail($id)['has_demo'] === false);
    foreach ([null, 0, 1, 'false', [], 'true'] as $bad) {
        try {
            $save($at+4, ['has_demo'=>$bad]);
            throw new RuntimeException('Non-boolean flag accepted');
        } catch (InvalidArgumentException $expected) {}
    }
    $check($save($at+4, ['has_demo'=>true]));
    $check(v2_steam_detail($id)['has_demo'] === true);
} finally {
    $db->rollBack();
    $db->exec('DROP TEMPORARY TABLE store_details');
}
echo "Steam demo round trip passed\n";
