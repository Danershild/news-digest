# Создаёт или обновляет две задачи Планировщика Windows: сводка утром и вечером.
# Время запуска хранится только в Планировщике Windows.
# Значения DefaultTime ниже используются, только когда задачи ещё нет.
# У уже существующей задачи время не меняется.
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = (Get-Command python).Source
$script = Join-Path $root "digest.py"

$action = New-ScheduledTaskAction -Execute $python -Argument "`"$script`"" -WorkingDirectory $root
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 20)

foreach ($t in @(@{Name="NewsDigestMorning"; DefaultTime="09:00"}, @{Name="NewsDigestEvening"; DefaultTime="17:00"})) {
    $existing = Get-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue
    if ($existing) {
        # Задача уже есть: обновляем только действие и параметры, триггер не трогаем.
        Set-ScheduledTask -TaskName $t.Name -Action $action -Settings $settings | Out-Null
    } else {
        $trigger = New-ScheduledTaskTrigger -Daily -At $t.DefaultTime
        Register-ScheduledTask -TaskName $t.Name -Action $action -Trigger $trigger -Settings $settings -Description "Новостная сводка в Telegram" | Out-Null
    }
    $times = (Get-ScheduledTask -TaskName $t.Name).Triggers | ForEach-Object { ([datetime]$_.StartBoundary).ToString("HH:mm") }
    Write-Host "Задача $($t.Name): запуск в $($times -join ', ')."
}
