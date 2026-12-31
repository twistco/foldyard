// SPDX-License-Identifier: Apache-2.0
// A guest-kernel rule for docs/git-boundary-scope.md: on the folders shared from your computer (9p,
// or FUSE for virtiofs), nobody in the VM may create, remove, rename, link or write a name your git
// would read as `.git`, nor go into a directory called that. A spike, not foldyard code. Loaded by
// guest root at boot; the box's user can't unload it. By name rather than by mount, so nothing your
// computer renames can shake it off, and it covers every depth, and worktrees made after boot.
// Mounting something of the VM's own over `.git` still works: that is how the box gets a `.git`.
#include <linux/types.h>
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>
#include <bpf/bpf_core_read.h>
#define EPERM 1
#define EACCES 13
#define V9FS 0x01021997
#define FUSE 0x65735546
#define FMODE_WRITE 2
#define CORE __attribute__((preserve_access_index))
struct qstr { union { struct { __u32 hash; __u32 len; }; __u64 hash_len; }; const unsigned char *name; } CORE;
struct super_block { unsigned long s_magic; } CORE;
struct hlist_node; struct hlist_head { struct hlist_node *first; } CORE;
struct hlist_node { struct hlist_node *next; } CORE;
struct dentry { struct qstr d_name; struct super_block *d_sb; union { struct hlist_node d_alias; } d_u; } CORE;
struct path { struct dentry *dentry; } CORE;
struct file { struct path f_path; unsigned int f_mode; } CORE;
typedef unsigned short umode_t;
struct inode { umode_t i_mode; struct super_block *i_sb; struct hlist_head i_dentry; } CORE;
struct iattr; struct mnt_idmap;
char LICENSE[] SEC("license") = "Dual BSD/GPL";

// `.git` as APFS, HFS+ and NTFS read it: any case, git's list of code points HFS+ ignores, and the
// 8.3 short name (git's is_hfs_dotgit / is_ntfs_dotgit, minus trailing dots and spaces, as `.git `).
static __always_inline int dotgit(struct dentry *d)
{
    unsigned char b[33] = {}, want[4] = {'.', 'g', 'i', 't'};
    int n = 0, magic = BPF_CORE_READ(d, d_sb, s_magic);
    if (magic != V9FS && magic != FUSE)
        return 0;
    __u32 len = BPF_CORE_READ(d, d_name.len);
    if (len < 4 || len > 32)
        return 0;
    if (bpf_probe_read_kernel_str(b, sizeof(b), BPF_CORE_READ(d, d_name.name)) < 0)
        return 0;
    if (len == 5 && (b[0] | 32) == 'g' && (b[1] | 32) == 'i' && (b[2] | 32) == 't' && b[3] == '~' && b[4] == '1')
        return 1;
    for (int i = 0; i < 32; i++) {
        unsigned char c = b[i & 31];
        if (!c)
            break;
        if (i < 30) {
            unsigned char c1 = b[(i + 1) & 31], c2 = b[(i + 2) & 31];
            if ((c == 0xe2 && c1 == 0x80 && ((c2 >= 0x8c && c2 <= 0x8f) || (c2 >= 0xaa && c2 <= 0xae))) ||
                (c == 0xe2 && c1 == 0x81 && c2 >= 0xaa && c2 <= 0xaf) || (c == 0xef && c1 == 0xbb && c2 == 0xbf)) {
                i += 2;
                continue;
            }
        }
        if (n >= 4)
            return (c == ' ' || c == '.') ? 1 : 0;
        if (c >= 'A' && c <= 'Z')
            c |= 32;
        if (c != want[n & 3])
            return 0;
        n++;
    }
    return n == 4;
}
// Every path through a directory asks for this, so refusing `.git` itself refuses everything below it.
// A directory has at most one dentry, so the first alias is its name.
SEC("lsm/inode_permission")
int BPF_PROG(p, struct inode *dir, int mask)
{
    if ((BPF_CORE_READ(dir, i_mode) & 0170000) != 0040000)
        return 0;
    int magic = BPF_CORE_READ(dir, i_sb, s_magic);
    if (magic != V9FS && magic != FUSE)
        return 0;
    struct hlist_node *n = BPF_CORE_READ(dir, i_dentry.first);
    if (!n)
        return 0;
    return dotgit((void *)n - bpf_core_field_offset(struct dentry, d_u.d_alias)) ? -EACCES : 0;
}
#define DENY(d) (dotgit(d) ? -EPERM : 0)
SEC("lsm/inode_create")  int BPF_PROG(c, struct inode *dir, struct dentry *d, umode_t m) { return DENY(d); }
SEC("lsm/inode_mkdir")   int BPF_PROG(k, struct inode *dir, struct dentry *d, umode_t m) { return DENY(d); }
SEC("lsm/inode_mknod")   int BPF_PROG(n, struct inode *dir, struct dentry *d, umode_t m) { return DENY(d); }
SEC("lsm/inode_symlink") int BPF_PROG(s, struct inode *dir, struct dentry *d, const char *t) { return DENY(d); }
SEC("lsm/inode_unlink")  int BPF_PROG(u, struct inode *dir, struct dentry *d) { return DENY(d); }
SEC("lsm/inode_rmdir")   int BPF_PROG(r, struct inode *dir, struct dentry *d) { return DENY(d); }
SEC("lsm/inode_link")    int BPF_PROG(l, struct dentry *o, struct inode *dir, struct dentry *d) { return dotgit(o) || dotgit(d) ? -EPERM : 0; }
SEC("lsm/inode_rename")  int BPF_PROG(v, struct inode *od, struct dentry *o, struct inode *nd, struct dentry *d) { return dotgit(o) || dotgit(d) ? -EPERM : 0; }
SEC("lsm/inode_setattr") int BPF_PROG(a, struct mnt_idmap *i, struct dentry *d, struct iattr *t) { return DENY(d); }
SEC("lsm/file_open")     int BPF_PROG(o, struct file *f) { return BPF_CORE_READ(f, f_mode) & FMODE_WRITE ? DENY(BPF_CORE_READ(f, f_path.dentry)) : 0; }
