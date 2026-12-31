"""The comparator: now, empty, mask -> how sure it is that a new object stands there, and where.

A module of the other scripts, nothing to run. Needs PyTorch: the environment .bench/s20/venv, never the program's.

Encoder on both pictures -> description on a grid -> now, empty, |difference|, share of the mask -> two small layers -> one vote
per cell -> score = the votes under the mask, the strong ones counting more (``sharp``).
"""
import torch
import torch.nn.functional as F
import torchvision
from torch import nn

FINE, COARSE = 24, 48                            # numbers per cell: 12x12 after ``low``, 6x6 after ``high``


class Encoder(nn.Module):
    """The first layers of MobileNetV3-small on one gray picture of 96x96."""

    def __init__(self, pretrained=False):
        super().__init__()
        weights = torchvision.models.MobileNet_V3_Small_Weights.IMAGENET1K_V1 if pretrained else None
        features = torchvision.models.mobilenet_v3_small(weights=weights).features
        self.low, self.high = features[:4], features[4:9]

    def forward(self, x):
        fine = self.low(x.repeat(1, 3, 1, 1))
        return fine, self.high(fine)


class Head(nn.Module):
    """Descriptions of the pictures and the mask -> score (logit), votes (logit per cell)."""

    def __init__(self, grid=12, ago=False, width=64, drop=.2, sharp=2., mask_channel=True, mask_weight=True, layers=1):
        super().__init__()
        self.grid, self.ago, self.sharp, self.mask_channel, self.mask_weight = grid, ago, sharp, mask_channel, mask_weight
        channels = FINE + COARSE if grid == 12 else COARSE
        parts = [nn.Conv2d(channels * (4 if ago else 3) + int(mask_channel), width, 1, bias=False), nn.BatchNorm2d(width),
                 nn.ReLU(), nn.Dropout2d(drop)]
        for _ in range(layers):
            parts += [nn.Conv2d(width, width, 3, padding=1, groups=width, bias=False), nn.Conv2d(width, width, 1, bias=False),
                      nn.BatchNorm2d(width), nn.ReLU()]
        self.mix = nn.Sequential(*parts)
        self.vote = nn.Conv2d(width, 1, 1)

    def join(self, fine, coarse):
        if self.grid == 12:
            return torch.cat([fine, F.interpolate(coarse, scale_factor=2., mode='nearest')], 1)
        return coarse

    def forward(self, now, empty, mask, ago=None):
        """``mask``: share of the mask per cell of the 12x12 grid; the others: (fine, coarse)."""
        now, empty = self.join(*now), self.join(*empty)
        if self.grid != 12:
            mask = F.avg_pool2d(mask, 12 // self.grid)
        parts = [now, empty, (now - empty).abs()]
        if self.ago:
            parts.append((now - self.join(*ago)).abs())
        if self.mask_channel:
            parts.append(mask)
        votes = self.vote(self.mix(torch.cat(parts, 1))).clamp(-8, 8)
        weight = mask + .05 if self.mask_weight else torch.ones_like(mask)
        weight = weight / weight.sum((2, 3), keepdim=True)
        if not self.sharp:
            return (votes * weight).sum((2, 3)), votes
        return torch.log((torch.exp(votes * self.sharp) * weight).sum((2, 3))) / self.sharp, votes


class Heads(nn.Module):
    """Several heads on the same descriptions; the mean of their scores and votes counts. Each learns for itself: their
    mistakes differ, and they cost next to nothing beside the encoder."""

    def __init__(self, count=1, **head):
        super().__init__()
        self.heads = nn.ModuleList(Head(**head) for _ in range(count))
        self.ago = self.heads[0].ago

    def each(self, *described):
        return [head(*described) for head in self.heads]

    def forward(self, *described):
        found = self.each(*described)
        return sum(score for score, _votes in found) / len(found), sum(votes for _score, votes in found) / len(found)


class Comparator(nn.Module):
    """x: now, empty, mask[, ago] as gray layers of 96x96 -> score (logit), votes (logit per cell)."""

    def __init__(self, pretrained=False, count=1, **head):
        super().__init__()
        self.encoder, self.head = Encoder(pretrained), Heads(count, **head)

    def forward(self, x):
        described = [self.encoder(x[:, i:i + 1]) for i in ((0, 1, 3) if self.head.ago else (0, 1))]
        return self.head(described[0], described[1], F.avg_pool2d(x[:, 2:3], 8), *described[2:])


def pooled(votes, mask, sharp):
    """Score (logit): the votes under the mask, the strong ones counting more."""
    weight = mask + .05
    weight = weight / weight.sum((2, 3), keepdim=True)
    return torch.log((torch.exp(votes * sharp) * weight).sum((2, 3))) / sharp


class Stacked(nn.Module):
    """Both pictures, their difference and the mask go through one encoder together, so it compares pixels and not
    descriptions; one pass instead of two. Every layer learns, from the ImageNet weights on. x: now, empty, mask."""

    def __init__(self, pretrained=False, grid=12, width=64, drop=.2, sharp=2., last=9):
        super().__init__()
        weights = torchvision.models.MobileNet_V3_Small_Weights.IMAGENET1K_V1 if pretrained else None
        features = torchvision.models.mobilenet_v3_small(weights=weights).features
        first, old = features[0][0], features[0][0].weight.data
        features[0][0] = nn.Conv2d(4, first.out_channels, first.kernel_size, first.stride, first.padding, bias=False)
        with torch.no_grad():                    # now, empty and their difference take the places of red, green and blue
            features[0][0].weight.copy_(torch.cat([old, old.mean(1, keepdim=True) * .5], 1))
        self.low, self.high, self.grid, self.sharp = features[:4], features[4:last], grid, sharp
        channels = COARSE + (FINE if grid == 12 else 0) + 1
        self.mix = nn.Sequential(nn.Conv2d(channels, width, 1, bias=False), nn.BatchNorm2d(width), nn.ReLU(), nn.Dropout2d(drop),
                                 nn.Conv2d(width, width, 3, padding=1, groups=width, bias=False), nn.Conv2d(width, width, 1, bias=False),
                                 nn.BatchNorm2d(width), nn.ReLU())
        self.vote = nn.Conv2d(width, 1, 1)

    def forward(self, x):
        now, empty, mask = x[:, :1], x[:, 1:2], x[:, 2:3]
        fine = self.low(torch.cat([now, empty, now - empty, mask], 1))
        coarse, share = self.high(fine), F.avg_pool2d(mask, 96 // self.grid)
        parts = [coarse, share] if self.grid == 6 else [fine, F.interpolate(coarse, scale_factor=2., mode='nearest'), share]
        votes = self.vote(self.mix(torch.cat(parts, 1))).clamp(-8, 8)
        return pooled(votes, share, self.sharp), votes


def losses(score, votes, answer, object_share, unknown_share, map_weight=1., positive=4., focal=0., objects=1.):
    """(loss of the score, loss of the map). ``answer``: 1, 0, -1 doubtful (its score teaches nothing). A cell is compared with
    its share of object; cells more than half unknown are ignored. ``focal``: how much less an easy sample counts;
    ``objects``: how much more an object counts than noise."""
    known = answer >= 0
    if known.any():
        right = answer[known].float()
        each = F.binary_cross_entropy_with_logits(score[known, 0], right, reduction='none')
        weight = 1 + (objects - 1) * right
        if focal:
            weight = weight * (1 - torch.exp(-each.detach())) ** focal
        whole = (each * weight).sum() / weight.sum().clamp(min=1e-3) if not focal else (each * weight).mean() * 2
    else:
        whole = score.sum() * 0
    if not map_weight:
        return whole, votes.sum() * 0
    if votes.shape[-1] != object_share.shape[-1]:
        ratio = object_share.shape[-1] // votes.shape[-1]
        object_share, unknown_share = F.avg_pool2d(object_share, ratio), F.avg_pool2d(unknown_share, ratio)
    seen = (unknown_share <= .5).float()
    cells = F.binary_cross_entropy_with_logits(votes, object_share, pos_weight=torch.tensor(positive), reduction='none')
    return whole, map_weight * (cells * seen).sum() / seen.sum().clamp(min=1)
