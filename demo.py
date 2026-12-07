from struct import pack

from playout import Playout


def main():
    playout = Playout(65535, window=4, frame_bytes=2)
    playout.push(pack('!Hh', 1, 12))
    playout.push(pack('!Hh', 65535, 5))
    for _ in range(3):
        frame = playout.tick()
        print(f'seq={frame.sequence} pcm={frame.pcm.hex()} concealed={frame.concealed}')
    print(f'late frame: {playout.push(pack("!Hh", 0, 9))}')


if __name__ == '__main__':
    main()
