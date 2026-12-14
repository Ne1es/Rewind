"""List selected public/declared DEX signatures without executing the APK."""
import argparse
import re
import struct
import zipfile
from functools import lru_cache


def inspect(data, selected):
    def u32(offset):
        return struct.unpack_from("<I",data,offset)[0]
    def u16(offset):
        return struct.unpack_from("<H",data,offset)[0]
    def uleb(offset):
        value=0
        for i in range(5):
            byte=data[offset+i]
            value |= (byte & 127) << (7*i)
            if not byte & 128:
                return value,offset+i+1
        raise ValueError("invalid uleb")
    if data[:4] != b"dex\n":
        raise ValueError("invalid dex")
    strings,types,protos,fieldids,methodids,classes=(u32(i) for i in (0x3c,0x44,0x4c,0x54,0x5c,0x64))

    @lru_cache(maxsize=16384)
    def string(index):
        _,offset=uleb(u32(strings+index*4))
        end=data.index(b"\0",offset)
        return data[offset:end].decode("utf-8","replace")

    @lru_cache(maxsize=8192)
    def type_(index):
        return string(u32(types+index*4))

    def proto(index):
        base=protos+12*index
        ret=type_(u32(base+4))
        off=u32(base+8)
        args="".join(type_(u16(off+4+i*2)) for i in range(u32(off))) if off else ""
        return "("+args+")"+ret

    def method(index):
        off=methodids+8*index
        return type_(u16(off)),string(u32(off+4)),proto(u16(off+2))

    def field(index):
        off=fieldids+8*index
        return type_(u16(off)),string(u32(off+4)),type_(u16(off+2))

    for i in range(u32(0x60)):
        base=classes+32*i
        class_name=type_(u32(base))
        if class_name not in selected:
            continue
        print(class_name)
        off=u32(base+24)
        if not off:
            continue
        sizes=[]
        for _ in range(4):
            size,off=uleb(off)
            sizes.append(size)
        for count in sizes[:2]:
            index=0
            for _ in range(count):
                delta,off=uleb(off)
                index+=delta
                flags,off=uleb(off)
                _,name,desc=field(index)
                if selected[class_name].search(name):
                    print(f"  FIELD {name} {desc} access=0x{flags:x}")
        for count in sizes[2:]:
            index=0
            for _ in range(count):
                delta,off=uleb(off)
                index+=delta
                flags,off=uleb(off)
                code,off=uleb(off)
                _,name,desc=method(index)
                if selected[class_name].search(name):
                    print(f"  METHOD {name}{desc} access=0x{flags:x} code=0x{code:x}")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("apk")
    parser.add_argument("classes",nargs="+",help="Fully qualified class and optional :regex")
    args=parser.parse_args()
    selected={}
    for entry in args.classes:
        name,_,pattern=entry.partition(":")
        selected["L"+name.replace(".","/")+";"]=re.compile(pattern or ".*")
    with zipfile.ZipFile(args.apk) as archive:
        for name in archive.namelist():
            if re.fullmatch(r"classes\d*\.dex",name):
                print(name)
                inspect(archive.read(name),selected)
