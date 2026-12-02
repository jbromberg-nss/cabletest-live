<#
.SYNOPSIS
Writes the cable tester image to a USB stick from Windows, instead of Rufus or Etcher.

.DESCRIPTION
Run it from an admin PowerShell:

    powershell -ExecutionPolicy Bypass -File image\write-stick.ps1 -Drive E

It shows which USB disk drive E: is on and what is on it, then asks before
erasing. The WHOLE stick is erased. Afterwards it has one 487 MiB FAT32
partition labelled CABLETEST.

Safety:
  - Only USB disks are accepted, and never this PC's boot or system disk.
  - With -Serial, the disk's serial number must match and there is no prompt.
  - With -RequireEmpty, a drive that has files on it is refused.
  - The partition table goes on last, after everything else has been written
    and read back, so Windows can never mount a half-written stick.
  - Before the write, the image file is checked against its .sha256 file.
  - After the write, the stick is read back and compared with the image.

If an earlier attempt failed halfway, the stick has no drive letter. Run the
script again with the same -Drive and -Serial and it finds the blank disk by
its serial number.
#>
param(
    [Parameter(Mandatory = $true)][string]$Drive,
    [string]$Image,
    [string]$Serial,
    [switch]$RequireEmpty
)
$ErrorActionPreference = 'Stop'
$Letter = $Drive.TrimEnd(':', '\').ToUpper()
if ($Letter -notmatch '^[A-Z]$') { throw "-Drive takes a drive letter, like E" }

$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this from an admin PowerShell: it writes to the disk directly."
}

# ---------------------------------------------------------------- the image
if (-not $Image) {
    $dist = Join-Path (Split-Path -Parent $PSScriptRoot) 'dist'
    $Image = Get-ChildItem -LiteralPath $dist -Filter 'cabletest-live-*.img' |
             Sort-Object LastWriteTime | Select-Object -Last 1 -ExpandProperty FullName
    if (-not $Image) { throw "No image in $dist. Build one, or pass -Image." }
}
$imgLen = (Get-Item -LiteralPath $Image).Length
$expected = $null
$shaFile = [IO.Path]::ChangeExtension($Image, '.sha256')
if (Test-Path -LiteralPath $shaFile) {
    $name = [IO.Path]::GetFileName($Image)
    $line = Get-Content -LiteralPath $shaFile | Where-Object { ($_ -split '\s+')[-1] -eq $name } |
            Select-Object -First 1
    if ($line) { $expected = ($line -split '\s+')[0].ToLower() }
}

# ---------------------------------------------------------------- the stick
$part = Get-Partition -DriveLetter $Letter -ErrorAction SilentlyContinue
$files = @()
if ($part) {
    $disk = Get-Disk -Number $part.DiskNumber
    $vol = Get-Volume -DriveLetter $Letter
    $files = @(Get-ChildItem -LiteralPath "${Letter}:\" -Force -Recurse -File -ErrorAction SilentlyContinue |
               Where-Object { $_.FullName -notlike "${Letter}:\System Volume Information\*" })
    $what = "volume '$($vol.FileSystemLabel)' ($($vol.FileSystem)), $($files.Count) files"
} elseif ($Serial) {
    # an earlier attempt erased the stick: find it by serial; it must be blank
    $disk = @(Get-Disk | Where-Object { "$($_.SerialNumber)".Trim() -eq $Serial })
    if ($disk.Count -ne 1) { throw "There is no drive ${Letter}: and no single disk with serial $Serial." }
    $disk = $disk[0]
    if (@(Get-Partition -DiskNumber $disk.Number -ErrorAction SilentlyContinue).Count) {
        throw "There is no drive ${Letter}:, and the disk with serial $Serial has partitions."
    }
    $what = "blank (no partitions)"
} else {
    throw "There is no drive ${Letter}:"
}
$n = $disk.Number
$serialNow = "$($disk.SerialNumber)".Trim()
"Drive ${Letter}: is disk $n, $($disk.FriendlyName), serial $serialNow, " +
    "$([math]::Round($disk.Size / 1GB, 1)) GB on $($disk.BusType)"
"  $what"
$files | Select-Object -First 8 | ForEach-Object { "    $($_.FullName)" }
"Image: $Image ($([math]::Round($imgLen / 1MB)) MiB)"

if ($disk.BusType -ne 'USB') { throw "Disk $n is not a USB disk (bus $($disk.BusType)). Refusing." }
if ($disk.IsBoot -or $disk.IsSystem) { throw "Disk $n is this PC's boot or system disk. Refusing." }
if ($disk.LogicalSectorSize -ne 512) { throw "Disk $n has $($disk.LogicalSectorSize)-byte sectors; the image needs 512." }
if ($imgLen % 1MB -or $imgLen -gt $disk.Size - 1MB) { throw "The image doesn't fit disk $n." }
if ($RequireEmpty -and $files.Count) { throw "Drive ${Letter}: has files on it and -RequireEmpty is set. Refusing." }
if ($Serial) {
    if ($serialNow -ne $Serial) { throw "Disk $n has serial $serialNow, not $Serial. Refusing." }
} else {
    $answer = Read-Host "Erase ALL of disk $n ($($disk.FriendlyName)) and write the image? Type YES"
    if ($answer -cne 'YES') { "Nothing written."; exit 1 }
}

# ---------------------------------------------------------------- write
Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
public static class CabletestRawDisk {
    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern SafeFileHandle CreateFile(string name, uint access, uint share, IntPtr security,
                                            uint disposition, uint flags, IntPtr template);
    // GENERIC_READ|GENERIC_WRITE, FILE_SHARE_READ|FILE_SHARE_WRITE, OPEN_EXISTING, FILE_FLAG_WRITE_THROUGH
    public static FileStream Open(int disk) {
        SafeFileHandle h = CreateFile(@"\\.\PhysicalDrive" + disk, 0xC0000000, 3, IntPtr.Zero, 3, 0x80000000, IntPtr.Zero);
        if (h.IsInvalid) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        return new FileStream(h, FileAccess.ReadWrite, 4096, false);
    }
}
'@

function Read-Exactly($stream, $buffer, [int]$offset, [int]$count) {
    $got = 0
    while ($got -lt $count) {
        $r = $stream.Read($buffer, $offset + $got, $count - $got)
        if ($r -le 0) { throw "Read stopped after $got of $count bytes" }
        $got += $r
    }
}
function Hex([byte[]]$hash) { -join ($hash | ForEach-Object { $_.ToString('x2') }) }

if ($part) {
    "Erasing disk $n..."
    Clear-Disk -Number $n -RemoveData -RemoveOEM -Confirm:$false
}

$chunk = 4MB
$buf = New-Object byte[] $chunk
$mbr = New-Object byte[] 512
$shaAll = [Security.Cryptography.SHA256]::Create()     # whole image, for the .sha256 check
$shaRest = [Security.Cryptography.SHA256]::Create()    # everything after sector 0
$shaBack = [Security.Cryptography.SHA256]::Create()    # what the stick returns
$src = [IO.File]::OpenRead($Image)
$dst = $null
$clock = [Diagnostics.Stopwatch]::StartNew()
try {
    $dst = [CabletestRawDisk]::Open($n)
    # Sector 0 (the partition table) is held back. Until it is written, Windows
    # sees a blank disk and won't mount or touch the FAT32 volume being written.
    $pos = [long]0
    while ($pos -lt $imgLen) {
        $len = [int][Math]::Min($chunk, $imgLen - $pos)
        Read-Exactly $src $buf 0 $len
        [void]$shaAll.TransformBlock($buf, 0, $len, $null, 0)
        $skip = 0
        if ($pos -eq 0) { [Array]::Copy($buf, $mbr, 512); $skip = 512 }
        [void]$shaRest.TransformBlock($buf, $skip, $len - $skip, $null, 0)
        [void]$dst.Seek($pos + $skip, 'Begin')
        $dst.Write($buf, $skip, $len - $skip)
        $pos += $len
        if ($pos % 64MB -eq 0) { "  written $([math]::Round($pos / 1MB)) of $([math]::Round($imgLen / 1MB)) MiB" }
    }
    [void]$shaAll.TransformFinalBlock($buf, 0, 0)
    [void]$shaRest.TransformFinalBlock($buf, 0, 0)
    $allHex = Hex $shaAll.Hash
    if ($expected -and $allHex -ne $expected) {
        throw "The image file doesn't match its .sha256 (read $allHex). The stick was left without a partition table."
    }
    # The old layout may have been GPT, which keeps a backup header in the last
    # sectors. Clear it so nothing mistakes the stick for the old layout.
    $zero = New-Object byte[] 1MB
    [void]$dst.Seek([long]$disk.Size - 1MB, 'Begin')
    $dst.Write($zero, 0, 1MB)
    $dst.Flush($true)
    "Wrote $([math]::Round($imgLen / 1MB)) MiB in $([math]::Round($clock.Elapsed.TotalSeconds)) s. Reading it back..."

    [void]$dst.Seek(512, 'Begin')
    $pos = [long]512
    while ($pos -lt $imgLen) {
        $len = [int][Math]::Min($chunk, $imgLen - $pos)
        Read-Exactly $dst $buf 0 $len
        [void]$shaBack.TransformBlock($buf, 0, $len, $null, 0)
        $pos += $len
    }
    [void]$shaBack.TransformFinalBlock($buf, 0, 0)
    if ((Hex $shaBack.Hash) -ne (Hex $shaRest.Hash)) {
        throw "Read-back MISMATCH: the stick doesn't hold what was written. It was left without a partition table. Try another stick or port."
    }

    # Everything checks out: now the partition table.
    [void]$dst.Seek(0, 'Begin')
    $dst.Write($mbr, 0, 512)
    $dst.Flush($true)
    $check = New-Object byte[] 512
    [void]$dst.Seek(0, 'Begin')
    Read-Exactly $dst $check 0 512
    if ((Hex $check) -ne (Hex $mbr)) { throw "Read-back MISMATCH on the partition table." }
} finally {
    if ($dst) { $dst.Dispose() }
    $src.Dispose()
}
"Read back and verified: the stick matches the image (sha256 $allHex)."

Update-Disk -Number $n
Start-Sleep -Seconds 3
$newVol = Get-Partition -DiskNumber $n -ErrorAction SilentlyContinue | Get-Volume -ErrorAction SilentlyContinue
if ($newVol -and $newVol.DriveLetter) {
    "Done. The stick is now drive $($newVol.DriveLetter): '$($newVol.FileSystemLabel)'. Eject it, then boot a PC from it (F12 on a Dell)."
} else {
    "Done. Unplug the stick and plug it back in to see the CABLETEST drive."
}
