<?php
declare(strict_types=1);

// Private snapshot reader. No public route or fallback to the Steam provider.
final class MicrosoftStoreReader {
    private PDO $db;

    public function __construct(string $path) {
        $this->db = new PDO('sqlite:'.$path, null, null, [
            PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
            PDO::SQLITE_ATTR_OPEN_FLAGS => PDO::SQLITE_OPEN_READONLY,
        ]);
        $this->db->exec('PRAGMA query_only=ON');
    }

    private static function card(array $r): array {
        $date = isset($r['releaseDateUtc']) ? strtotime($r['releaseDateUtc']) : false;
        $votes = $r['ratingCount'] ?? null;
        $rating = $r['averageRating'] ?? null;
        return [
            'package' => 'ms:'.$r['productId'], 'platform' => 'microsoft',
            'title' => $r['title'], 'developer' => $r['developerName'] ?? $r['publisherName'] ?? null,
            'category' => $r['categoryId'] ?? null, 'url' => $r['url'],
            'icon' => $r['iconUrl'] ?? null, 'card_image' => $r['boxArtUrl'] ?? $r['posterArtUrl'] ?? $r['iconUrl'] ?? null,
            'release_ts' => $date === false ? null : $date,
            'rating_count' => $votes, 'rating' => $votes !== 0 && $rating >= 1 && $rating <= 5 ? $rating : null,
            'rating_scope' => 'US', 'installs' => null, 'availability' => null,
            'is_bundle' => $r['isBundle'] ?? null, 'price' => $r['displayPrice'] ?? null,
            'is_free' => is_numeric($r['price'] ?? null) ? (float)$r['price'] === 0.0 : null,
        ];
    }

    public function detail(string $package): ?array {
        if (!preg_match('/^ms:[a-z0-9]{12,14}$/D', $package)) {
            throw new InvalidArgumentException('Invalid Microsoft product ID');
        }
        $q = $this->db->prepare('SELECT data FROM games WHERE game_key=?');
        $q->execute([$package]);
        $data = $q->fetchColumn();
        if ($data === false) return null;
        $r = json_decode($data, true, 64, JSON_THROW_ON_ERROR);
        return self::card($r) + ['description' => $r['description'] ?? null,
            'screenshots' => $r['screenshots'] ?? [], 'trailers' => $r['trailers'] ?? [], 'microsoft' => $r];
    }

    public function search(string $query, int $limit = 24, int $offset = 0, bool $includeBundles = true): array {
        $query = trim($query);
        if (strlen($query) > 200 || $limit < 1 || $limit > 100 || $offset < 0) {
            throw new InvalidArgumentException('Invalid search parameters');
        }
        $base = 'SELECT g.data FROM games g';
        $filter = $includeBundles ? '1' : '(g.bundle IS NULL OR g.bundle=0)';
        $pending = $this->db->query("SELECT 1 FROM sqlite_master WHERE name='staged_runs'")->fetchColumn();
        if ($query === '') {
            $sql = "$base WHERE $filter ORDER BY g.title COLLATE NOCASE, g.rowid";
        } elseif ($pending) {
            $sql = "$base WHERE $filter AND instr(lower(g.title||' '||coalesce(g.developer,'')||' '||
                coalesce(json_extract(g.data,'$.description'),'')),lower(:term))>0 ORDER BY g.title COLLATE NOCASE,g.rowid";
        } else {
            $sql = "$base JOIN search ON search.rowid=g.rowid WHERE search MATCH :term AND $filter
                    ORDER BY bm25(search,10,4,1), g.rowid";
        }
        $q = $this->db->prepare($sql.' LIMIT :n OFFSET :start');
        if ($query !== '') $q->bindValue(':term', $pending?$query:'"'.str_replace('"', '""', $query).'"');
        $q->bindValue(':n', $limit, PDO::PARAM_INT);
        $q->bindValue(':start', $offset, PDO::PARAM_INT);
        $q->execute();
        $cards = [];
        while (($row = $q->fetchColumn()) !== false) {
            $cards[] = self::card(json_decode($row, true, 64, JSON_THROW_ON_ERROR));
        }
        return $cards;
    }
}
