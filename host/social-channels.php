<?php
declare(strict_types=1);

function social_channel_fields(array $row, string $platform): array
{
    foreach (['subscriber_count', 'total_videos'] as $key) {
        if ($row[$key] !== null) $row[$key] = (int)$row[$key];
    }
    $row['id_username'] = $platform === 'youtube' ? '@'.$row['id'] : $row['id'];
    return $row;
}

function social_default_channel(PDO $db, string $platform, string $id): ?array
{
    $stmt = $db->prepare('SELECT id, name, subscriber_count, total_videos, icon_url
        FROM social_default_channels WHERE platform = ? AND id = ?');
    $stmt->execute([$platform, $platform === 'youtube' ? ltrim($id, '@') : $id]);
    $row = $stmt->fetch(PDO::FETCH_ASSOC);
    if (!$row) return null;
    return ['platform' => $platform, 'channel' => social_channel_fields($row, $platform), 'games' => [], 'videos' => []];
}

function social_channel_page(PDO $db, array $params): array
{
    $platform = $params['platform'] ?? 'all';
    $query = $params['q'] ?? '';
    $page = filter_var($params['page'] ?? 1, FILTER_VALIDATE_INT, ['options'=>['min_range'=>1]]);
    if (!in_array($platform, ['all','youtube'], true) || !is_string($query)
        || !mb_check_encoding($query, 'UTF-8') || mb_strlen($query, 'UTF-8') > 128 || !$page) {
        throw new InvalidArgumentException('Invalid channel filters');
    }
    $sort = match ($params['order'] ?? 'followers-desc') {
        'followers-desc' => 'subscriber_count DESC, id DESC',
        'followers-asc' => 'subscriber_count ASC, id ASC',
        'name' => 'name ASC, id ASC',
        default => throw new InvalidArgumentException('Invalid channel order')
    };
    // YouTube is the only enabled source. Keep the platform prefix on the sort indexes.
    $where = 'platform = ?';
    $args = ['youtube'];
    $query = trim($query);
    if ($query !== '') {
        $handleOnly = str_starts_with($query, '@');
        $where .= $handleOnly ? ' AND LOCATE(?, id) > 0' : ' AND (LOCATE(?, id) > 0 OR LOCATE(?, name) > 0)';
        $args[] = $handleOnly ? substr($query, 1) : $query;
        if (!$handleOnly) $args[] = $query;
    }
    $count = $db->prepare("SELECT COUNT(*) FROM social_default_channels WHERE $where");
    $count->execute($args);
    $total = (int)$count->fetchColumn();
    $size = 100;
    $pages = max(1, (int)ceil($total / $size));
    $page = min($page, $pages);
    $offset = ($page - 1) * $size;
    $stmt = $db->prepare("SELECT platform, id, name, subscriber_count, total_videos, icon_url
        FROM social_default_channels WHERE $where ORDER BY $sort LIMIT $size OFFSET $offset");
    $stmt->execute($args);
    $channels = [];
    while ($row = $stmt->fetch(PDO::FETCH_ASSOC)) {
        $channels[] = social_channel_fields($row, $row['platform']);
    }
    return compact('channels','total','page','pages') + ['per_page'=>$size];
}
