"""Group messages must not disappear when accounts or groups are deleted."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from .models import Comment, Community, CommunityMember, Message, Post

User = get_user_model()


class MessageSafetyTests(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.admin = User.objects.create_user(username='groupadmin', password='x')
        self.member = User.objects.create_user(username='member', password='x')
        self.leaver = User.objects.create_user(username='leaver', password='x')
        self.group = Community.objects.create(
            name='Nigerians in Sydney', slug='ng-syd', description='d', creator=self.admin,
        )
        for u, role in [(self.admin, 'admin'), (self.member, 'member'), (self.leaver, 'member')]:
            CommunityMember.objects.create(community=self.group, user=u, role=role, status='approved')

    def _history(self, user, **params):
        self.client.force_authenticate(user=user)
        return self.client.get(reverse('community_messages', args=[self.group.pk]), params)

    # 1. Deleting an account keeps its messages, posts and comments.
    def test_deleted_account_keeps_messages_as_deleted_user(self):
        msg = Message.objects.create(community=self.group, sender=self.leaver, content='hi all')
        post = Post.objects.create(community=self.group, author=self.leaver, content='a post')
        Comment.objects.create(post=post, author=self.leaver, content='a comment')
        self.leaver.delete()

        msg.refresh_from_db()
        self.assertIsNone(msg.sender)
        self.assertTrue(Post.objects.filter(pk=post.pk).exists())
        self.assertEqual(Comment.objects.filter(post=post).count(), 1)

        res = self._history(self.member)
        self.assertEqual(res.status_code, 200)
        rows = res.data['results'] if isinstance(res.data, dict) else res.data
        self.assertEqual([r['sender_username'] for r in rows], ['Deleted user'])

    def test_deleting_the_creator_keeps_the_group(self):
        Message.objects.create(community=self.group, sender=self.member, content='still here')
        self.admin.delete()
        self.assertTrue(Community.objects.filter(pk=self.group.pk).exists())
        self.assertEqual(Message.objects.filter(community=self.group).count(), 1)

    # 2. Deleting a group hides it; messages stay and it can be restored.
    def test_deleting_a_group_hides_it_and_keeps_messages(self):
        Message.objects.create(community=self.group, sender=self.member, content='keep me')
        self.client.force_authenticate(user=self.admin)
        res = self.client.delete(reverse('community_detail', args=[self.group.pk]))
        self.assertEqual(res.status_code, 204)

        self.group.refresh_from_db()
        self.assertFalse(self.group.is_active)
        self.assertEqual(self.group.deleted_by, self.admin)
        self.assertIsNotNone(self.group.deleted_at)
        self.assertEqual(Message.objects.filter(community=self.group).count(), 1)

        # Hidden from members: no detail page, no chat history.
        self.assertEqual(self.client.get(reverse('community_detail', args=[self.group.pk])).status_code, 404)
        self.assertEqual(self._history(self.member).status_code, 403)

    def test_admin_panel_cannot_erase_groups(self):
        from django.contrib.admin.sites import site
        model_admin = site._registry[Community]
        self.assertFalse(model_admin.has_delete_permission(request=None))

    # 3. Who deleted a message, and when, is recorded.
    def test_deleting_a_message_records_who_and_when(self):
        msg = Message.objects.create(community=self.group, sender=self.member, content='oops')
        self.client.force_authenticate(user=self.admin)
        res = self.client.delete(
            reverse('delete_community_message', args=[self.group.pk, msg.pk])
        )
        self.assertIn(res.status_code, (200, 204))
        msg.refresh_from_db()
        self.assertTrue(msg.is_deleted)
        self.assertEqual(msg.deleted_by, self.admin)
        self.assertIsNotNone(msg.deleted_at)

    # 4. Older messages can be loaded page by page.
    def test_load_older_messages(self):
        start = timezone.now() - timedelta(hours=2)
        msgs = []
        for i in range(120):
            m = Message.objects.create(community=self.group, sender=self.member, content=f'm{i}')
            Message.objects.filter(pk=m.pk).update(created_at=start + timedelta(seconds=i))
            msgs.append(m)

        def contents(res):
            rows = res.data['results'] if isinstance(res.data, dict) else res.data
            return [r['content'] for r in rows]

        # Each page is in chat order (oldest first).
        first = contents(self._history(self.member))
        self.assertEqual(first, [f'm{i}' for i in range(70, 120)])

        second = contents(self._history(self.member, before=msgs[70].pk))
        self.assertEqual(second, [f'm{i}' for i in range(20, 70)])

        third = contents(self._history(self.member, before=msgs[20].pk))
        self.assertEqual(third, [f'm{i}' for i in range(0, 20)])

        self.assertEqual(contents(self._history(self.member, before=msgs[0].pk)), [])

    def test_load_older_ignores_messages_from_other_groups(self):
        other = Community.objects.create(name='Other', slug='other', description='d', creator=self.admin)
        foreign = Message.objects.create(community=other, sender=self.admin, content='secret')
        res = self._history(self.member, before=foreign.pk)
        rows = res.data['results'] if isinstance(res.data, dict) else res.data
        self.assertEqual(rows, [])
