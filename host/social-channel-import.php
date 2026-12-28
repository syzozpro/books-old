<?php
declare(strict_types=1);
if (PHP_SAPI !== 'cli') exit(1);

function social_validate_channel(array $row): void
{
    if (array_keys($row) !== ['id', 'name', 'subscriber_count', 'total_videos', 'icon_url']
        || !is_string($row['id']) || !preg_match('/^[\p{L}\p{M}\p{N}_.·-]{1,128}$/uD', $row['id'])
        || !is_string($row['name']) || trim($row['name']) === '' || mb_strlen($row['name'], 'UTF-8') > 255) {
        throw new RuntimeException('Invalid channel identity or unexpected fields');
    }
    foreach (['subscriber_count', 'total_videos'] as $field) {
        if ($row[$field] !== null && (!is_int($row[$field]) || $row[$field] < 0)) {
            throw new RuntimeException('Invalid channel count');
        }
    }
    $url = $row['icon_url'];
    if ($url !== null && (!is_string($url) || strlen($url) > 2048 ||
        !str_starts_with($url, 'https://') || !filter_var($url, FILTER_VALIDATE_URL))) {
        throw new RuntimeException('Invalid channel icon');
    }
}

function social_write_channels(PDO $db, array $batch): void
{
    $values = implode(',', array_fill(0, count($batch), '(?,?,?,?,?,?,?,?)'));
    $stmt = $db->prepare("INSERT INTO social_default_channels
        (platform,id,name,subscriber_count,total_videos,icon_url,source_run,observed_at)
        VALUES $values ON DUPLICATE KEY UPDATE
            id=VALUES(id), name=VALUES(name), subscriber_count=VALUES(subscriber_count),
            total_videos=VALUES(total_videos), icon_url=VALUES(icon_url),
            source_run=VALUES(source_run), observed_at=VALUES(observed_at)");
    $stmt->execute(array_merge(...$batch));
}

function social_import(PDO $db, string $path, string $source, string $observed, bool $check): array
{
    $input = gzopen($path, 'rb');
    $header = json_decode(gzgets($input, 4096), true, 8, JSON_THROW_ON_ERROR);
    if ($header['version'] !== 1 || $header['platform'] !== 'youtube' || $header['source'] !== $source
        || !ctype_digit($source) || !is_int($header['count']) || $header['count'] < 1) {
        throw new RuntimeException('Invalid channel export header');
    }
    $platform = $header['platform'];
    $db->beginTransaction();
    try {
        $latest = $db->prepare('SELECT source_run FROM social_default_channels
            WHERE platform=? ORDER BY source_run DESC LIMIT 1 FOR UPDATE');
        $latest->execute([$platform]);
        if ((int)$latest->fetchColumn() > (int)$source) throw new RuntimeException('Stale channel export');
        $hash = hash_init('sha256');
        $batch = [];
        $count = 0;
        $last = null;
        while (($line = gzgets($input, 16384)) !== false) {
            $row = json_decode($line, true, 8, JSON_THROW_ON_ERROR);
            social_validate_channel($row);
            if ($last !== null && strcmp($last, $row['id']) >= 0) throw new RuntimeException('Unsorted or duplicate channels');
            $last = $row['id'];
            hash_update($hash, $line);
            $batch[] = [$platform, ...array_values($row), $source, $observed];
            ++$count;
            if (count($batch) === 250) {
                social_write_channels($db, $batch);
                $batch = [];
            }
        }
        if ($count !== $header['count']) throw new RuntimeException('Incomplete channel list');
        if ($batch) social_write_channels($db, $batch);
        $verify = $db->prepare('SELECT COUNT(*) FROM social_default_channels WHERE platform=? AND source_run=?');
        $verify->execute([$platform, $source]);
        if ((int)$verify->fetchColumn() !== $count) throw new RuntimeException('Channel identity collision');
        if ($check) $db->rollBack();
        else $db->commit();
        return ['source' => $source, 'channels' => $count, 'sha256' => hash_final($hash), 'committed' => !$check];
    } catch (Throwable $error) {
        if ($db->inTransaction()) $db->rollBack();
        throw $error;
    } finally {
        gzclose($input);
    }
}

if (realpath($_SERVER['SCRIPT_FILENAME']) === __FILE__) {
    require_once __DIR__.'/bootstrap.php';
    if ($argc !== 5 || !in_array($argv[4], ['--check', '--apply'], true)) exit(2);
    echo json_encode(social_import(catalog_v2_db(), $argv[1], $argv[2], $argv[3], $argv[4] === '--check'),
        JSON_THROW_ON_ERROR)."\n";
}
