from rest_framework import viewsets, permissions, status
from rest_framework.decorators import api_view, permission_classes, action
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied
from rest_framework.fields import BooleanField
from django.shortcuts import get_object_or_404
from django.core.exceptions import ValidationError
from django.db.models import Sum, Count
from django.utils import timezone

from myapp.api.models.houses import House, HousePointRecord, HouseMembership, SyncLock
from myapp.api.models.users import CustomUser
from myapp.api.serializers import HouseSerializer, HousePointRecordSerializer, HouseMembershipSerializer, EventActionRecordPostSerializer
from myapp.api.permissions import IsStaffOrReadOnly, IsHouseLeaderOrReadOnly, IsHouseLeaderOfMember, is_admin
from myapp.api.utils_points import points_error


def wants_house_leader(data):
    """Whether a request body asks for is_house_leader true (DRF's BooleanField rules)."""
    try:
        return data.get("is_house_leader") in BooleanField.TRUE_VALUES
    except (AttributeError, TypeError):
        # Not a dict, or an unhashable value: the serializer rejects it with a 400
        return False


def user_has_house(data):
    """Whether the user named in a membership request body already has a house."""
    try:
        return HouseMembership.objects.filter(user__user_id=data.get("user")).exists()
    except (AttributeError, TypeError, ValueError, ValidationError):
        # Not a dict or not a valid id: the serializer rejects it with a 400
        return False


def is_leader_of(user, house):
    """Whether the user is currently a leader of this house."""
    return HouseMembership.objects.filter(user=user, house=house, is_house_leader=True).exists()


class HouseViewSet(viewsets.ModelViewSet):
    queryset = House.objects.all()
    serializer_class = HouseSerializer
    permission_classes = [IsStaffOrReadOnly]


class HousePointRecordViewSet(viewsets.ModelViewSet):
    queryset = HousePointRecord.objects.all().order_by('-date_added')
    serializer_class = HousePointRecordSerializer
    # Writes are for officers only; leaders use add-member-points for their own house
    permission_classes = [permissions.IsAuthenticated, IsStaffOrReadOnly]

    def get_queryset(self):
        queryset = HousePointRecord.objects.all().order_by('-date_added')
        house = self.request.query_params.get('house', None)
        if house is not None:
            queryset = queryset.filter(house__name=house)
        return queryset

    def perform_create(self, serializer):
        # Set the added_by field to the current user
        serializer.save(added_by=self.request.user)

    def perform_update(self, serializer):
        # Only allow the user who added the points or an admin to edit them
        record = self.get_object()
        if not is_admin(self.request.user) and record.added_by != self.request.user:
            raise permissions.PermissionDenied("You can only edit point records that you added.")

        # Get the original points value
        original_points = record.points
        # Get the new points value
        new_points = float(self.request.data.get('points', original_points))
        # Calculate the difference
        points_difference = new_points - original_points

        # Update the member's individual points if there's a member associated
        if record.member and points_difference != 0:
            try:
                membership = HouseMembership.objects.get(user=record.member, house=record.house)
                membership.points += points_difference
                membership.save()
            except HouseMembership.DoesNotExist:
                pass

        # A record's house and who added it never change
        serializer.save(house=record.house, added_by=record.added_by)

    def perform_destroy(self, instance):
        # Only allow the user who added the points or an admin to delete them
        if not is_admin(self.request.user) and instance.added_by != self.request.user:
            raise permissions.PermissionDenied("You can only delete point records that you added.")

        # Update the member's individual points if there's a member associated
        if instance.member:
            try:
                membership = HouseMembership.objects.get(user=instance.member, house=instance.house)
                membership.points -= instance.points
                membership.save()
            except HouseMembership.DoesNotExist:
                pass

        instance.delete()


class HouseMembershipViewSet(viewsets.ModelViewSet):
    queryset = HouseMembership.objects.all()
    serializer_class = HouseMembershipSerializer
    permission_classes = [permissions.IsAuthenticated, IsHouseLeaderOrReadOnly]
    lookup_field = 'user__user_id'
    lookup_url_kwarg = 'user_id'

    def get_queryset(self):
        queryset = HouseMembership.objects.all()
        house = self.request.query_params.get('house', None)
        if house is not None:
            queryset = queryset.filter(house__name=house)
        user = self.request.query_params.get('user', None)
        if user is not None:
            queryset = queryset.filter(user__user_id=user)
        return queryset

    LEADER_ONLY_FIELDS = ("is_house_leader", "house", "user")

    def create(self, request, *args, **kwargs):
        # Only officers make house leaders
        if not is_admin(request.user) and wants_house_leader(request.data):
            raise PermissionDenied("Only officers can make house leaders.")
        # Leaders can't pull someone out of another house: a user has one house
        if not is_admin(request.user) and user_has_house(request.data):
            raise PermissionDenied("This user is already in a house; ask an officer to move them.")
        return super().create(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        # Leaders remove plain members of a house they lead, nobody else
        if not is_admin(request.user):
            membership = self.get_object()
            if membership.is_house_leader or not is_leader_of(request.user, membership.house):
                raise PermissionDenied("You can only remove members of a house you lead.")
        return super().destroy(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        # Only officers change who leads, or move a membership to another house or user
        if not is_admin(request.user) and any(key in request.data for key in self.LEADER_ONLY_FIELDS):
            raise PermissionDenied("Only officers can change a membership's leader flag, house or user.")
        return super().update(request, *args, **kwargs)

    def perform_create(self, serializer):
        # Check if the user is a house leader of the house they're trying to add a member to
        if not is_admin(self.request.user):
            try:
                house_name = self.request.data.get('house')
                membership = HouseMembership.objects.get(user=self.request.user, house__name=house_name)
                if not membership.is_house_leader:
                    raise permissions.PermissionDenied("You must be a house leader to add members to this house.")
            except HouseMembership.DoesNotExist:
                raise permissions.PermissionDenied("You must be a member of this house to add members to it.")

        serializer.save()

    def perform_destroy(self, instance):
        """Delete all point records associated with the member being removed from the house"""
        # Get the user and house from the membership instance
        user = instance.user
        house = instance.house

        # Delete all point records for this member in this house
        HousePointRecord.objects.filter(member=user, house=house).delete()

        # Now delete the membership
        instance.delete()


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def get_user_house(request):
    """Get the house of the current user"""
    try:
        membership = HouseMembership.objects.get(user=request.user)
        return Response({
            'house': membership.house.name,
            'color': membership.house.color,
            'is_leader': membership.is_house_leader,
            'individual_points': membership.individual_points
        })
    except HouseMembership.DoesNotExist:
        return Response({'detail': 'User is not a member of any house'}, status=status.HTTP_404_NOT_FOUND)


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def get_house_leaderboard(request):
    """Get the leaderboard of all houses"""
    houses = House.objects.all()
    leaderboard = []

    for house in houses:
        total_points = house.total_points
        member_count = HouseMembership.objects.filter(house=house).count()
        leaderboard.append({
            'name': house.name,
            'color': house.color,
            'total_points': total_points,
            'member_count': member_count
        })

    # Sort by total points in descending order
    leaderboard = sorted(leaderboard, key=lambda x: x['total_points'], reverse=True)

    return Response(leaderboard)


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def get_house_members_leaderboard(request, house_name):
    """Get the leaderboard of members within a specific house"""
    house = get_object_or_404(House, name=house_name)
    memberships = HouseMembership.objects.filter(house=house)

    leaderboard = []
    for membership in memberships:
        leaderboard.append({
            'user_id': membership.user.user_id,
            'name': f"{membership.user.preferred_name} {membership.user.last_name}",
            'is_leader': membership.is_house_leader,
            'individual_points': membership.individual_points
        })

    # Sort by individual points in descending order
    leaderboard = sorted(leaderboard, key=lambda x: x['individual_points'], reverse=True)

    return Response(leaderboard)


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def get_house_points_history(request, house_name):
    """Get the history of points for a specific house"""
    house = get_object_or_404(House, name=house_name)
    # Exclude records with 0 points from history
    records = HousePointRecord.objects.filter(house=house).exclude(points=0).order_by('date_added')

    # Group by event (description) and aggregate
    from collections import defaultdict
    event_groups = defaultdict(lambda: {'points': 0, 'date': None, 'member_count': 0, 'members': []})
    
    for record in records:
        event_name = record.description or "Manual Entry"
        event_groups[event_name]['points'] += record.points
        event_groups[event_name]['member_count'] += 1
        if event_groups[event_name]['date'] is None or record.date_added < event_groups[event_name]['date']:
            event_groups[event_name]['date'] = record.date_added
        
        # Track which members participated
        if record.member:
            member_name = f"{record.member.preferred_name} {record.member.last_name}"
            if member_name not in event_groups[event_name]['members']:
                event_groups[event_name]['members'].append(member_name)

    # Convert to list and sort by date
    history = []
    cumulative_points = 0
    
    sorted_events = sorted(event_groups.items(), key=lambda x: x[1]['date'])
    
    for event_name, data in sorted_events:
        cumulative_points += data['points']
        history.append({
            'event': event_name,
            'date': data['date'],
            'points': data['points'],
            'cumulative_points': cumulative_points,
            'member_count': data['member_count'],
            'members': ', '.join(data['members']) if data['members'] else 'House'
        })

    return Response(history)

@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def get_user_point_history(request, user_id):
    """Get all point records given to a specific user"""
    # Permission check first: allow officer (checking after the lookup told
    # non-officers which user ids exist)
    if not is_admin(request.user):
        return Response({'detail': 'Permission denied.'}, status=status.HTTP_403_FORBIDDEN)

    member = get_object_or_404(CustomUser, user_id=user_id)

    # Exclude records with 0 points from history
    records = HousePointRecord.objects.filter(member=member).exclude(points=0).order_by('date_added')

    history = []
    for record in records:
        history.append({
            'id': record.id,
            'date': record.date_added,
            'points': record.points,
            'description': record.description or "Manual Entry",
            'added_by': {
                'id': record.added_by.user_id if record.added_by else None,
                'name': f"{record.added_by.preferred_name} {record.added_by.last_name}" if record.added_by else "System"
            }
        })

    return Response(history)

@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated, IsHouseLeaderOfMember])
def add_member_points(request, user_id):
    """Add points to a member by a house leader"""
    # Get the member user
    member = get_object_or_404(CustomUser, user_id=user_id)

    # Get the house membership of the member
    try:
        member_membership = HouseMembership.objects.get(user=member)
        house = member_membership.house
    except HouseMembership.DoesNotExist:
        return Response({'detail': 'Member is not in any house'}, status=status.HTTP_400_BAD_REQUEST)

    # Leaders add points only to other members of their own house
    if not is_admin(request.user) and (member == request.user or not is_leader_of(request.user, house)):
        return Response({'detail': 'You can only add points to other members of a house you lead.'},
                        status=status.HTTP_403_FORBIDDEN)

    # Validate the request data
    if 'points' not in request.data:
        return Response({'detail': 'Points field is required'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        points = float(request.data['points'])
    except (ValueError, TypeError):
        return Response({'detail': 'Points must be a number'}, status=status.HTTP_400_BAD_REQUEST)
    error = points_error(points)
    if error:
        return Response({'detail': error}, status=status.HTTP_400_BAD_REQUEST)
    if points <= 0:
        return Response({'detail': 'Points must be positive'}, status=status.HTTP_400_BAD_REQUEST)

    description = request.data.get('description', 'Points added by house leader')

    # Create a house point record for the house
    house_record = HousePointRecord.objects.create(
        house=house,
        points=points,
        description=description,
        added_by=request.user,
        member=member  # Add the member who earned the points
    )

    # Calculate the updated points total
    updated_points = member_membership.individual_points

    return Response({
        'detail': f'Added {points} points to {member.preferred_name} {member.last_name}',
        'house_record': HousePointRecordSerializer(house_record).data,
        'member_points': updated_points
    }, status=status.HTTP_201_CREATED)


@api_view(['PUT'])
@permission_classes([permissions.IsAuthenticated])
def edit_point_record(request, record_id):
    """Edit a point record"""
    record = get_object_or_404(HousePointRecord, id=record_id)

    # Check permissions: officers, or the house's current leader
    if not is_admin(request.user) and not is_leader_of(request.user, record.house):
        return Response({'detail': 'You can only edit point records of a house you lead.'},
                        status=status.HTTP_403_FORBIDDEN)

    # Validate the request data
    if 'points' not in request.data:
        return Response({'detail': 'Points field is required'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        points = float(request.data['points'])
    except (ValueError, TypeError):
        return Response({'detail': 'Points must be a number'}, status=status.HTTP_400_BAD_REQUEST)
    error = points_error(points)
    if error:
        return Response({'detail': error}, status=status.HTTP_400_BAD_REQUEST)
    if points <= 0:
        return Response({'detail': 'Points must be positive'}, status=status.HTTP_400_BAD_REQUEST)

    description = request.data.get('description', record.description)

    # Update the record
    record.points = points
    record.description = description
    record.save()

    return Response({
        'detail': f'Updated point record for {record.house.name}',
        'house_record': HousePointRecordSerializer(record).data
    })


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def sync_house_points(request):
    """Sync house points - runs the sync script and returns results"""
    # The sync deletes and rebuilds house records and memberships: officers only
    if not is_admin(request.user):
        return Response({'detail': 'Only officers can sync house points.'}, status=status.HTTP_403_FORBIDDEN)

    try:
        # Get or create the global sync lock
        sync_lock, created = SyncLock.objects.get_or_create(id=1)
        
        # Check if sync is already in progress
        if sync_lock.is_syncing:
            return Response(
                {'detail': 'Sync currently in progress. Please wait for the previous sync to complete.'},
                status=status.HTTP_429_TOO_MANY_REQUESTS
            )
        
        # Set sync as in progress
        sync_lock.is_syncing = True
        sync_lock.started_at = timezone.now()
        sync_lock.save()
        
        try:
            from myapp.api.utils import sync_house_points_from_events
            
            result = sync_house_points_from_events()
            
            if result.get('success'):
                message = result.get('message', 'Sync successful!')
                return Response({'detail': message}, status=status.HTTP_200_OK)
            else:
                error_message = result.get('message', 'Sync failed')
                return Response({'detail': error_message}, status=status.HTTP_400_BAD_REQUEST)
        finally:
            # Always clear the lock, even if an error occurs
            sync_lock.is_syncing = False
            sync_lock.save()
    except Exception as e:
        # Ensure lock is cleared even in case of unexpected error
        try:
            sync_lock = SyncLock.objects.get(id=1)
            sync_lock.is_syncing = False
            sync_lock.save()
        except:
            pass
        error_msg = str(e)
        return Response({'detail': f'Sync error: {error_msg}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['DELETE'])
@permission_classes([permissions.IsAuthenticated])
def delete_point_record(request, record_id):
    """Delete a point record"""
    record = get_object_or_404(HousePointRecord, id=record_id)

    # Check permissions: officers, or the house's current leader
    if not is_admin(request.user) and not is_leader_of(request.user, record.house):
        return Response({'detail': 'You can only delete point records of a house you lead.'},
                        status=status.HTTP_403_FORBIDDEN)

    # Store information for the response
    house_name = record.house.name
    points = record.points

    # Delete the record
    record.delete()

    return Response({
        'detail': f'Deleted point record of {points} points from {house_name}'
    })