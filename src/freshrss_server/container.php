<?php
declare(strict_types=1);

// Executed by the host CLI as www-data inside the FreshRSS container.
require 'cli/_cli.php';

function openSqlite(string $path, int $mode): SQLite3 {
    $db = new SQLite3($path, $mode);
    $db->enableExceptions(true);
    $db->busyTimeout(5000);
    return $db;
}

function feedDatabase(string $command, string $user): void {
    $config = FreshRSS_Context::systemConf();
    $path = USERS_PATH . "/$user/db.sqlite";
    if (($config->db['type'] ?? null) !== 'sqlite' || $user === '' || !is_file($path)) {
        if ($command === 'status') {
            echo "Latest feed update: unavailable (SQLite setup required)\n";
            return;
        }
        throw new RuntimeException('Finish FreshRSS setup with SQLite before backing up or restoring.');
    }

    $restore = $command === 'restore';
    $db = openSqlite($path, $restore ? SQLITE3_OPEN_READWRITE : SQLITE3_OPEN_READONLY);
    if ($command === 'status') {
        $last = (int)$db->querySingle('SELECT MAX(lastUpdate) FROM feed');
        echo "Latest feed update ($user): ", $last > 0 ? gmdate('Y-m-d H:i:s', $last) . ' UTC' : 'never', "\n";
        return;
    }

    $temp = tempnam(sys_get_temp_dir(), '.freshrss-');
    if ($temp === false) {
        throw new RuntimeException('Could not create a temporary file.');
    }
    try {
        if ($restore && !file_put_contents($temp, STDIN)) {
            throw new RuntimeException('Could not read the backup from stdin.');
        }
        $snapshot = openSqlite($temp, $restore ? SQLITE3_OPEN_READONLY : SQLITE3_OPEN_READWRITE);
        if (!$restore) {
            if (!$db->backup($snapshot) || !$snapshot->close() || !readfile($temp)) {
                throw new RuntimeException('Could not write the SQLite backup.');
            }
            return;
        }

        $tables = $snapshot->querySingle("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'
            AND name IN ('feed', 'entry', 'entrytmp', 'category', 'tag', 'entrytag')");
        if ($tables !== 6 || $snapshot->querySingle('PRAGMA quick_check') !== 'ok') {
            throw new RuntimeException('Not a valid FreshRSS SQLite backup.');
        }
        if (!$snapshot->backup($db)) {
            throw new RuntimeException('Could not restore the SQLite backup.');
        }
        invalidateHttpCache($user);
        echo "Restored the feed database for $user.\n";
    } finally {
        unlink($temp);
    }
}

try {
    $command = $argv[1] ?? '';
    if (!in_array($command, ['backup', 'restore', 'status'], true)) {
        throw new RuntimeException('Unknown container operation.');
    }
    $user = FreshRSS_Context::systemConf()->default_user;
    if ($command !== 'status' && !FreshRSS_user_Controller::checkUsername($user)) {
        throw new RuntimeException('Finish the FreshRSS setup wizard first.');
    }
    feedDatabase($command, $user);
} catch (Throwable $error) {
    fail($error->getMessage());
}
