import zlib from 'node:zlib';

const SIG_LOCAL = 0x04034b50;
const SIG_CENTRAL = 0x02014b50;
const SIG_EOCD = 0x06054b50;
const UINT32_MAX = 0xffffffff;
const MAX_ENTRY_BYTES = 128 * 1024 * 1024;

let CRC_TABLE = null;
function crc32(data) {
  if (!CRC_TABLE) {
    CRC_TABLE = new Uint32Array(256);
    for (let n = 0; n < 256; n++) {
      let c = n;
      for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
      CRC_TABLE[n] = c >>> 0;
    }
  }
  let crc = 0xffffffff;
  for (let i = 0; i < data.length; i++) crc = CRC_TABLE[(crc ^ data[i]) & 0xff] ^ (crc >>> 8);
  return (crc ^ 0xffffffff) >>> 0;
}

/**
 * 判断缓冲区是否为 ZIP 容器（本地文件头签名 PK\x03\x04）。
 * @param {Buffer} buf
 * @returns {boolean}
 */
export function isZipBuffer(buf) {
  return Buffer.isBuffer(buf) && buf.length >= 4 && buf.readUInt32LE(0) === SIG_LOCAL;
}

function findEocdOffset(buf) {
  if (buf.length < 22) {
    throw new Error('ZIP 结构损坏：文件过短，缺少中央目录结尾记录（EOCD）');
  }
  const minOffset = Math.max(0, buf.length - 22 - 0xffff);
  for (let i = buf.length - 22; i >= minOffset; i--) {
    if (buf.readUInt32LE(i) === SIG_EOCD && i + 22 + buf.readUInt16LE(i + 20) === buf.length) {
      return i;
    }
  }
  throw new Error('ZIP 结构损坏：未找到中央目录结尾记录（EOCD）');
}

/**
 * 纯 Node 读取 ZIP 容器（只支持 stored/deflate、非加密、非 ZIP64）。
 * 返回的条目保持中央目录顺序，目录条目不返回。
 * @param {Buffer} buf
 * @returns {Array<{ name: string, data: Buffer, method: number, compressedSize: number, uncompressedSize: number }>}
 */
export function readZipEntries(buf) {
  if (!isZipBuffer(buf)) {
    throw new Error('不是 ZIP 容器（缺少 PK\\x03\\x04 文件头）');
  }
  const eocd = findEocdOffset(buf);
  const diskNo = buf.readUInt16LE(eocd + 4);
  const cdDiskNo = buf.readUInt16LE(eocd + 6);
  const entriesOnDisk = buf.readUInt16LE(eocd + 8);
  const totalEntries = buf.readUInt16LE(eocd + 10);
  const cdSize = buf.readUInt32LE(eocd + 12);
  const cdOffset = buf.readUInt32LE(eocd + 16);

  if (diskNo !== 0 || cdDiskNo !== 0 || entriesOnDisk !== totalEntries) {
    throw new Error('不支持分卷 ZIP 工程文件');
  }
  if (totalEntries === 0xffff || cdOffset === UINT32_MAX || cdSize === UINT32_MAX) {
    throw new Error('不支持 ZIP64 格式的工程文件');
  }
  if (cdOffset + cdSize > buf.length) {
    throw new Error('ZIP 结构损坏：中央目录越界');
  }

  const entries = [];
  let cursor = cdOffset;
  for (let i = 0; i < totalEntries; i++) {
    if (cursor + 46 > buf.length || buf.readUInt32LE(cursor) !== SIG_CENTRAL) {
      throw new Error(`ZIP 结构损坏：中央目录第 ${i + 1} 条记录签名无效`);
    }
    const flags = buf.readUInt16LE(cursor + 8);
    const method = buf.readUInt16LE(cursor + 10);
    const expectedCrc = buf.readUInt32LE(cursor + 16);
    const compressedSize = buf.readUInt32LE(cursor + 20);
    const uncompressedSize = buf.readUInt32LE(cursor + 24);
    const nameLen = buf.readUInt16LE(cursor + 28);
    const extraLen = buf.readUInt16LE(cursor + 30);
    const commentLen = buf.readUInt16LE(cursor + 32);
    const localOffset = buf.readUInt32LE(cursor + 42);
    const nameStart = cursor + 46;
    const nameEnd = nameStart + nameLen;
    if (nameEnd + extraLen + commentLen > buf.length) {
      throw new Error(`ZIP 结构损坏：中央目录第 ${i + 1} 条记录越界`);
    }
    const name = buf.subarray(nameStart, nameEnd).toString('utf8');
    cursor = nameEnd + extraLen + commentLen;

    if (flags & 0x1) {
      throw new Error(`不支持加密的 ZIP 条目: ${name}`);
    }
    if (compressedSize === UINT32_MAX || uncompressedSize === UINT32_MAX || localOffset === UINT32_MAX) {
      throw new Error(`不支持 ZIP64 条目: ${name}`);
    }
    if (name.endsWith('/') || name.endsWith('\\')) {
      continue;
    }
    if (uncompressedSize > MAX_ENTRY_BYTES) {
      throw new Error(`ZIP 条目解压后过大（声称 ${uncompressedSize} 字节，上限 ${MAX_ENTRY_BYTES}）: ${name}`);
    }
    if ((method !== 0 && method !== 8) || localOffset + 30 > buf.length) {
      throw new Error(`不支持的 ZIP 条目（method=${method}）: ${name}`);
    }
    if (buf.readUInt32LE(localOffset) !== SIG_LOCAL) {
      throw new Error(`ZIP 结构损坏：条目本地文件头无效: ${name}`);
    }
    const localNameLen = buf.readUInt16LE(localOffset + 26);
    const localExtraLen = buf.readUInt16LE(localOffset + 28);
    const dataStart = localOffset + 30 + localNameLen + localExtraLen;
    const dataEnd = dataStart + compressedSize;
    if (dataEnd > buf.length) {
      throw new Error(`ZIP 结构损坏：条目数据越界: ${name}`);
    }

    let data;
    if (method === 0) {
      data = Buffer.from(buf.subarray(dataStart, dataEnd));
    } else {
      try {
        data = zlib.inflateRawSync(buf.subarray(dataStart, dataEnd), { maxOutputLength: uncompressedSize + 1 });
      } catch (err) {
        throw new Error(`ZIP 条目解压失败 ${name}: ${err.message}`);
      }
    }
    if (data.length !== uncompressedSize) {
      throw new Error(`ZIP 条目长度不符 ${name}: 期望 ${uncompressedSize}，实际 ${data.length}`);
    }
    if (crc32(data) !== expectedCrc) {
      throw new Error(`ZIP 条目 CRC 校验失败: ${name}`);
    }
    entries.push({ name, data, method, compressedSize, uncompressedSize });
  }
  return entries;
}
