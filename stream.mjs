const symbols = process.argv.slice(2);
if (!symbols.length || symbols.some(s => !/^[A-Z]{1,6}$/.test(s))) process.exit(1);

function decode(data) {
    const b = Buffer.from(data, 'base64');
    let offset = 0;
    function integer() {
        let n = 0;
        for (let i = 0; i < 10 && offset < b.length; i++) {
            const u = b[offset++];
            n += (u & 127) * 128 ** i;
            if (!(u & 128)) return n;
        }
        throw Error();
    }
    const a = {};
    while (offset < b.length) {
        const key = integer();
        const field = key >> 3;
        switch (key & 7) {
        case 0:
            a[field] = integer();
            break;
        case 1:
            offset += 8;
            break;
        case 2: {
            const size = integer();
            if (field === 1) a[1] = b.toString('utf8', offset, offset + size);
            offset += size;
            break;
        }
        case 5:
            a[field] = b.readFloatLE(offset);
            offset += 4;
            break;
        default:
            throw Error();
        }
    }
    if (offset !== b.length || !symbols.includes(a[1]) || a[3] % 2 !== 0 ||
        !Number.isSafeInteger(a[3]) || !(a[2] > 0)) return;
    const item = [a[1], a[2], a[3] / 2000, a[7], a[15], a[16]];
    process.stdout.write(JSON.stringify(item) + '\n');
}

let last = Date.now();
const socket = new WebSocket('wss://streamer.finance.yahoo.com/?version=2');
const subscribe = () => socket.send(JSON.stringify({subscribe: symbols}));
socket.onopen = subscribe;
socket.onmessage = event => {
    try {
        const obj = JSON.parse(event.data);
        if (obj.type !== 'pricing') return;
        decode(obj.message);
        last = Date.now();
    } catch {}
};
socket.onerror = socket.onclose = () => process.exit(1);
process.stdout.on('error', () => process.exit(0));
setInterval(() => {
    if (Date.now() - last > 90000) process.exit(2);
    if (socket.readyState === 1) subscribe();
}, 30000);
