<?php
declare(strict_types=1);

function social_default_channel(PDO $db, string $platform, string $id): ?array
{
    $stmt = $db->prepare('SELECT id, name, subscriber_count, total_videos, icon_url
        FROM social_default_channels WHERE platform = ? AND id = ?');
    $stmt->execute([$platform, $platform === 'youtube' ? ltrim($id, '@') : $id]);
    $row = $stmt->fetch(PDO::FETCH_ASSOC);
    if (!$row) return null;
    foreach (['subscriber_count', 'total_videos'] as $key) {
        if ($row[$key] !== null) $row[$key] = (int)$row[$key];
    }
    $row['id_username'] = $platform === 'youtube' ? '@'.$row['id'] : $row['id'];
    return ['platform' => $platform, 'channel' => $row, 'games' => [], 'videos' => []];
}
