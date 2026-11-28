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

function stageFile(string $directory): string {
    $path = tempnam($directory, '.freshrss-');
    if ($path === false) {
        throw new RuntimeException('Could not create a temporary file.');
    }
    return $path;
}

function feedDatabase(string $command, string $user): void {
    $config = FreshRSS_Context::systemConf();
    $path = USERS_PATH . "/$user/db.sqlite";
    if (($config->db['type'] ?? null) !== 'sqlite' || $user === '' || !is_file($path)) {
        if ($command === 'status') {
            echo "Last feed update: unavailable (SQLite setup required)\n";
            return;
        }
        throw new RuntimeException('Finish FreshRSS setup with SQLite before backing up or restoring.');
    }

    $restore = $command === 'restore';
    $db = openSqlite($path, $restore ? SQLITE3_OPEN_READWRITE : SQLITE3_OPEN_READONLY);
    if ($command === 'status') {
        $last = (int)$db->querySingle('SELECT MAX(lastUpdate) FROM feed');
        echo "Last feed update ($user): ", $last > 0 ? gmdate('Y-m-d H:i:s', $last) . ' UTC' : 'never', "\n";
        return;
    }

    $temp = stageFile(sys_get_temp_dir());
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

function accountSettings(string $command, string $user): void {
    $path = USERS_PATH . "/$user/config.php";
    if (!is_file($path)) {
        throw new RuntimeException('The default account has no settings file.');
    }

    if ($command === 'backup-settings') {
        $settings = require $path;
        if (!is_array($settings) || !is_string($settings['language'] ?? null)) {
            throw new RuntimeException('Could not read the current account settings.');
        }
        echo json_encode(['user' => $user, 'settings' => $settings],
            JSON_THROW_ON_ERROR | JSON_PRETTY_PRINT | JSON_PRESERVE_ZERO_FRACTION), "\n";
        return;
    }

    // The input is data, not a PHP file to execute.
    $backup = json_decode(stream_get_contents(STDIN), true, 512, JSON_THROW_ON_ERROR);
    $settings = $backup['settings'] ?? null;
    if (($backup['user'] ?? null) !== $user || !is_array($settings) || !is_string($settings['language'] ?? null)) {
        throw new RuntimeException("Not a settings backup for account $user.");
    }

    $contents = "<?php\nreturn " . var_export($settings, true) . ";\n";
    $directory = dirname($path);
    $temp = stageFile($directory);
    try {
        if (dirname($temp) !== $directory || file_put_contents($temp, $contents) !== strlen($contents) || !rename($temp, $path)) {
            throw new RuntimeException('Could not replace the account settings.');
        }
    } finally {
        if (is_file($temp)) {
            unlink($temp);
        }
    }
    invalidateHttpCache($user);
    echo "Restored the account settings for $user.\n";
}

function runFreshRssCli(string ...$args): int {
    $process = proc_open([PHP_BINARY, '-d', 'display_errors=stderr', ...$args], [STDIN, STDOUT, STDERR], $pipes);
    if (!is_resource($process)) {
        throw new RuntimeException('Could not start the FreshRSS CLI command.');
    }
    return proc_close($process);
}

function transferOpml(string $command, string $user): int {
    if ($command === 'export') {
        return runFreshRssCli('cli/export-opml-for-user.php', '--user', $user);
    }

    $temp = stageFile(sys_get_temp_dir());
    try {
        // FreshRSS selects its importer based on the filename.
        if (!rename($temp, $temp . '.opml')) {
            throw new RuntimeException('Could not stage the OPML file.');
        }
        $temp .= '.opml';
        if (!file_put_contents($temp, STDIN)) {
            throw new RuntimeException('Could not read an OPML document from stdin.');
        }
        return runFreshRssCli('cli/import-for-user.php', '--user', $user, '--filename', $temp);
    } finally {
        unlink($temp);
    }
}

try {
    $command = $argv[1] ?? '';
    $user = FreshRSS_Context::systemConf()->default_user;
    if ($command !== 'status' && !FreshRSS_user_Controller::checkUsername($user)) {
        throw new RuntimeException('Finish the FreshRSS setup wizard first.');
    }
    switch ($command) {
        case 'backup':
        case 'restore':
        case 'status':
            feedDatabase($command, $user);
            break;
        case 'backup-settings':
        case 'restore-settings':
            accountSettings($command, $user);
            break;
        case 'import':
        case 'export':
            exit(transferOpml($command, $user));
        default:
            throw new RuntimeException('Unknown container operation.');
    }
} catch (Throwable $error) {
    fail($error->getMessage());
}
