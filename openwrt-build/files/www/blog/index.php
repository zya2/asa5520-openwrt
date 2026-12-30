<?php
// ASA 5520 OpenWrt v3 sample page. Replace this file with your blog.
// Files in /www/blog live in the persistent overlay and survive reboots.
header('Content-Type: text/html; charset=UTF-8');
$exts = get_loaded_extensions();
sort($exts);
?>
<!DOCTYPE html>
<html lang="ja">
<head><meta charset="UTF-8"><title>ASA 5520 PHP</title></head>
<body>
<h1>ASA 5520 PHP Web Server</h1>
<p>PHP <?php echo htmlspecialchars(PHP_VERSION, ENT_QUOTES, 'UTF-8'); ?> is running.</p>
<p>Computed by PHP: 6 * 7 = <?php echo 6 * 7; ?></p>
<p>Date: <?php echo date('Y-m-d H:i:s T'); ?></p>
<p>Extensions: <?php echo htmlspecialchars(implode(', ', $exts), ENT_QUOTES, 'UTF-8'); ?></p>
</body>
</html>
