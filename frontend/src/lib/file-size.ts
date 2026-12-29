const units = ["B", "KiB", "MiB", "GiB", "TiB"]

export function fileSize(bytes: number) {
  const index = bytes ? Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024))) : 0
  return `${(bytes / 1024 ** index).toLocaleString("ko-KR", { maximumFractionDigits: 2 })} ${units[index]}`
}

export function bitRate(bitsPerSecond: number) {
  const mega = bitsPerSecond >= 1_000_000
  return `${(bitsPerSecond / (mega ? 1_000_000 : 1000)).toLocaleString("ko-KR", { maximumFractionDigits: 1 })} ${mega ? "Mbps" : "kbps"}`
}
